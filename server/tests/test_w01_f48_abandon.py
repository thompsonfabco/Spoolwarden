"""F48, fourth round: an abandon that began is only ever finished as an abandon, and neither word says it worked on mixed
files or on the wrong database. The databases are real PostgreSQL ones; services, root and the failures are stand-ins."""
from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import shutil
from dataclasses import replace
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode as dm, perms, safe_fs
from spoolwarden.backup import policy
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import activation_archive, conninfo, datastore_rebind, restore
from spoolwarden.enterprise.store.restore import bound_run, command, marks, swap
from spoolwarden.enterprise.store.restore import files as restore_files
from spoolwarden.enterprise.store.restore import journal as restore_journal
from spoolwarden.import_adapters import core
from spoolwarden.plugins.print_management import admission_anchor
from test_w01_f48_host_files import CUTOVER, DUMP, ETC, STATE, STATION, WEB, _journal, _manifest, _write_archive, real_pair

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]

DATABASE_XML = "enterprise/database.xml"    # the live database settings, which no restore writes
NEW = {**real_pair("new"), "config.xml": b"new-config"}    # what the backup holds
OLD = dict(real_pair("old"))    # what the Hub holds before the restore
# Kill points are numbered from 1. Each range ends past its abandon's last one (18 and 103 changes were counted), which
# the test of the last number asserts.
KILL_POINTS = {"same_hub": range(1, 31), "new_machine": range(1, 121)}


def _roots(monkeypatch, tmp_path) -> SimpleNamespace:
    """The four roots below tmp_path, holding the old certificate pair, and a work folder."""
    folders = {name: tmp_path / "host" / name for name in (ETC, STATE, WEB, STATION)}
    for folder in folders.values():
        folder.mkdir(parents=True)
    source = core.Source(folders[ETC], folders[STATE], folders[WEB], tmp_path / "inventory", tmp_path / "backups")
    monkeypatch.setattr(policy, "roots", lambda: list(folders.items()))
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    for name, data in OLD.items():
        (folders[ETC] / name).write_bytes(data)
    work = tmp_path / "work"
    work.mkdir()
    return SimpleNamespace(roots=folders, etc=folders[ETC], work=work, tmp=tmp_path)


def _archive_of(host, dump: bytes) -> None:
    members = {(ETC, name): data for name, data in NEW.items()}
    _write_archive(host.work / restore_files.ARCHIVE, members, bootstrap=set(members), dump=dump)


def _open_words(monkeypatch, connect) -> None:
    """`command.resume` and `command.abandon` as root would run them, on the test cluster."""
    monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", True)
    monkeypatch.setattr(command, "connect", connect)
    monkeypatch.setattr(command.leftovers, "remove", lambda: None)
    monkeypatch.setattr(command, "_with_services_stopped",
                        lambda step, _run, out: [out(line) for line in step() or ()] and 0)
    monkeypatch.setattr(bound_run, "_services_stopped", lambda: None)


def _say(word) -> tuple[int, str]:
    said: list[str] = []    # the lines the owner was shown
    return word(out=said.append), "\n".join(said)


def _raise_once(monkeypatch, owner, name: str, error: BaseException, when=lambda *a: True) -> None:
    real = getattr(owner, name)    # the function that works from the second time on
    left = [True]    # emptied once the failure happened

    def failing(*args, **kwargs):
        if left and when(*args):
            left.clear()
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, failing)


def _cluster(epg):
    psycopg = pytest.importorskip("psycopg")

    def raw(name, autocommit, user="postgres"):
        return psycopg.connect(epg.cluster.conninfo(dbname=name, user=user), autocommit=autocommit)

    return raw


def _names(raw) -> set[str]:
    with contextlib.closing(raw("postgres", True)) as admin:
        return swap.database_names(admin)


def _is_old(raw, database: str) -> bool:
    """Whether `database` is the one from before the restore: only it has the schema made after the backup."""
    with contextlib.closing(raw(database, True)) as conn:
        return conn.execute("SELECT to_regnamespace('since_backup') IS NOT NULL").fetchone()[0]


def _drop_databases(raw, *names: str) -> None:
    with contextlib.closing(raw("postgres", True)) as admin:
        for name in names:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _bound_hub(epg, tmp_path, monkeypatch) -> SimpleNamespace:
    """A bound Hub with a backup to restore, before the restore begins."""
    raw = _cluster(epg)
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(admission_anchor, "_trusted_owner", os.geteuid)
    monkeypatch.setattr(perms, "apply", lambda name, fd, *a, **k: os.fchmod(fd, 0o640))
    config.paths().etc.mkdir(parents=True, exist_ok=True)
    config.paths().etc.chmod(0o755)
    monkeypatch.setattr(datastore_rebind, "_connect", lambda name: raw(name, False, "sw_owner"))
    monkeypatch.setattr(datastore_rebind, "conninfo",
                        SimpleNamespace(load_config=lambda *a, **k: SimpleNamespace(dbname=epg.dbname)))
    with epg.connect() as su:
        su.execute("DELETE FROM sw_meta.import_pending")
        su.execute(r"UPDATE ops.schema_migration SET name = regexp_replace(name, '^\d+_(.*)\.sql$', '\1')")
    manifest = restore.pg_dump_restore.dump_to_file(tmp_path / "d.dump")
    with epg.connect() as su:
        su.execute("DELETE FROM inventory.save_intent")
        su.execute("DELETE FROM ops.inventory_outbox")
        su.execute("CREATE SCHEMA since_backup")
    host = _roots(monkeypatch, tmp_path)
    _archive_of(host, (tmp_path / "d.dump").read_bytes())
    _open_words(monkeypatch, raw)
    names = (epg.dbname, f"{epg.dbname}_restore", f"{epg.dbname}_before_restore")

    def start() -> list[str]:
        return bound_run.start(raw, tmp_path / "d.dump", manifest, host.work, with_host_files=True)

    return SimpleNamespace(host=host, raw=raw, names=names, start=start)


@pytest.fixture
def same_hub(epg, tmp_path, monkeypatch):
    """A bound Hub whose restore with the host files stopped at "rebound": the re-bind failed once."""
    hub = _bound_hub(epg, tmp_path, monkeypatch)
    host, raw, names = hub.host, hub.raw, hub.names
    _raise_once(monkeypatch, datastore_rebind, "bind_above", restore_journal.Refused("binding", "stand-in"))
    with pytest.raises(restore_journal.Refused):
        hub.start()
    assert restore_journal.load().phase == "rebound" and (host.etc / "key.pem").read_bytes() == NEW["key.pem"]

    def restored() -> None:
        assert {n: (host.etc / n).read_bytes() for n in NEW} == NEW
        assert _names(raw) & set(names) == {names[0], names[2]} and not _is_old(raw, names[0])
        assert dm.read_mode().record.database_name == names[0]

    yield SimpleNamespace(host=host, raw=raw, names=names, restored=restored)
    _drop_databases(raw, names[1], names[2])


def _clean_install(epg, tmp_path, monkeypatch, *, generation: int = 0) -> SimpleNamespace:
    """A new machine with a backup to restore, before the restore begins. The record is a stand-in; the two databases are
    real and empty."""
    raw = _cluster(epg)
    live = f"{epg.dbname}_nm"    # the install's own database
    names = (live, f"{live}_restore", f"{live}_before_restore")
    with contextlib.closing(raw("postgres", True)) as admin:
        admin.execute(f'CREATE DATABASE "{names[0]}" TEMPLATE template0')
        admin.execute(f'CREATE DATABASE "{names[1]}" TEMPLATE template0')
    with contextlib.closing(raw(live, True)) as conn:
        conn.execute("CREATE SCHEMA since_backup")
    host = _roots(monkeypatch, tmp_path)
    events, token = host.roots[STATE] / "events", host.etc / "github_token"    # the install's own stores
    events.mkdir()
    (events / "log").write_bytes(b"own")
    token.write_bytes(b"token")
    events.chmod(0o750)
    token.chmod(0o640)
    monkeypatch.setattr(conninfo, "load_config", lambda *_a, **_k: SimpleNamespace(dbname=live))    # its database.xml
    monkeypatch.setattr(dm, "seal_roots", lambda: tuple(host.roots.values()))
    monkeypatch.setattr(activation_archive, "ARCHIVE", tmp_path / "archive")
    record = SimpleNamespace(mode=dm.LEGACY_SPLIT, cutover_id="", generation=generation, epoch=0, database_name=live, reason="")
    state = SimpleNamespace(mode=dm.LEGACY_SPLIT, record=record)    # what `read_mode` answers
    monkeypatch.setattr(dm, "read_mode", lambda *a: state)
    monkeypatch.setattr(restore_journal, "_move", lambda *a, **k: None)    # no record to hold or release
    _open_words(monkeypatch, raw)

    def bind(_connect, journal) -> None:
        state.mode = record.mode = dm.ENTERPRISE_PG
        record.cutover_id, record.epoch = CUTOVER, 1
        with contextlib.closing(raw("postgres", True)) as admin:
            marks.put(admin, journal.live_db, marks.Mark(journal.restore_id, marks.LIVE, marks.BOUND))

    monkeypatch.setattr(restore_files, "_bind_new", bind)
    monkeypatch.setattr(bound_run, "_record_bound", lambda *_a: None)    # no row to read: the record is as bound
    journal = restore_journal.Journal(hashlib.sha256(DUMP).hexdigest(), CUTOVER, dm.LEGACY_SPLIT, "", generation, *names,
                                      host_files=True, restore_id="f48-new-machine")
    _archive_of(host, DUMP)

    def start() -> list[str]:
        restore_files.prepare(journal, _manifest(), host.work, with_host_files=True)
        begun = replace(journal, phase="target-verified", done=True)
        restore_journal.save(begun)
        with contextlib.closing(raw("postgres", True)) as admin:    # as `restore_new` marks them
            marks.put(admin, names[0], marks.Mark(begun.restore_id, marks.KEPT, marks.LOADED))
            marks.put(admin, names[1], marks.Mark(begun.restore_id, marks.SCRATCH, marks.LOADED))
            return restore_files._forward_new(raw, admin, begun)

    return SimpleNamespace(host=host, raw=raw, names=names, start=start)


@pytest.fixture
def new_machine(epg, tmp_path, monkeypatch):
    """A new machine whose restore with the host files stopped at "rebound": the first record was not written."""
    hub = _clean_install(epg, tmp_path, monkeypatch)
    host, raw, names, token = hub.host, hub.raw, hub.names, hub.host.etc / "github_token"
    _raise_once(monkeypatch, restore_files, "_bind_new", restore_journal.Refused("binding", "stand-in"))
    with pytest.raises(restore_journal.Refused):
        hub.start()
    assert restore_journal.load().phase == "rebound" and not token.exists()

    def restored() -> None:
        assert {n: (host.etc / n).read_bytes() for n in NEW} == NEW and not token.exists()
        assert _names(raw) & set(names) == {names[0], names[2]} and not _is_old(raw, names[0])

    yield SimpleNamespace(host=host, raw=raw, names=names, restored=restored)
    _drop_databases(raw, *names)


@pytest.fixture(params=["same_hub", "new_machine"])
def stopped(request):
    hub = request.getfixturevalue(request.param)    # the Hub with a restore stopped at "rebound"
    hub.new = request.param == "new_machine"
    return hub


def _as_before(hub) -> None:
    """The Hub as it was before the restore, with nothing of the restore left."""
    etc = hub.host.etc
    assert {name: (etc / name).read_bytes() for name in OLD} == OLD and not (etc / "config.xml").exists()
    assert not list(hub.host.tmp.joinpath("host").rglob("*.conversion-pending"))
    assert _names(hub.raw) & set(hub.names) == {hub.names[0]} and _is_old(hub.raw, hub.names[0])
    assert restore_journal.load() is None and not restore_files._own_folder().exists()
    if hub.new:
        events, token = hub.host.roots[STATE] / "events", etc / "github_token"
        assert (events / "log").read_bytes() == b"own" and token.read_bytes() == b"token"
        assert events.stat().st_mode & 0o7777 == 0o750 and token.stat().st_mode & 0o7777 == 0o640
        assert not dm.find_seals()


def _fail_the_abandon(monkeypatch, row: str) -> None:
    """One of the three ways of the review's finding 1."""
    lost = pytest.importorskip("psycopg").OperationalError("lost connection")
    if row == "disk-full":
        _raise_once(monkeypatch, restore_files.conversion_files, "write", OSError(errno.ENOSPC, "No space left"),
                    lambda _fd, name, *_a: name == "key.pem")
    else:
        _raise_once(monkeypatch, swap, "_rename" if row == "rename" else "_drop", lost)


@pytest.mark.parametrize("marked", [True, False], ids=["marked", "unmarked"])
@pytest.mark.parametrize("row", ["disk-full", "rename", "drop"])
def test_a_resume_after_a_half_done_abandon_never_says_it_worked(stopped, monkeypatch, row, marked):
    _fail_the_abandon(monkeypatch, row)
    assert _say(command.abandon)[0] == 1
    assert restore_journal.load().abandoning
    if not marked:      # an abandon of the parent commit left no mark: what is there is checked
        restore_journal.save(replace(restore_journal.load(), abandoning=False))
    rc, said = _say(command.resume)
    assert rc == 1 and "restore --abandon" in said and "is kept as" not in said
    assert not marked or "being abandoned" in said and "--resume" not in said
    assert restore_files._own_folder().exists()     # the copies are kept
    assert _say(command.abandon)[0] == 0
    _as_before(stopped)


def _abandon_killed_at(point: int) -> int:
    """`command.abandon` in a child process that dies before its `point`th change; the child's exit code."""
    child = os.fork()
    if child:
        return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    code = 70       # the child fell over
    try:
        seen = [0]      # changes begun so far
        removals = (os.unlink, os.remove)    # the calls that may find nothing to do

        def counted(real):
            def call(*args, **kwargs):
                if real in removals:    # removing what is not there is no change, so not a point
                    try:
                        os.lstat(args[0], dir_fd=kwargs.get("dir_fd"))
                    except FileNotFoundError:
                        return real(*args, **kwargs)
                seen[0] += 1
                if seen[0] == point:
                    os._exit(99)
                return real(*args, **kwargs)
            if real in os.supports_dir_fd:
                os.supports_dir_fd.add(call)
            return call

        for name in ("unlink", "remove", "replace", "rename", "rmdir"):
            setattr(os, name, counted(getattr(os, name)))
        swap._rename, swap._drop = counted(swap._rename), counted(swap._drop)
        code = command.abandon(out=lambda _line: None)
    finally:
        os._exit(code)


@pytest.mark.parametrize("stopped,point", [(kind, point) for kind, points in KILL_POINTS.items() for point in points],
                         indirect=["stopped"])
def test_an_abandon_killed_anywhere_ends_whole(stopped, point):
    code = _abandon_killed_at(point)
    assert code in (0, 99)
    assert point != KILL_POINTS["new_machine" if stopped.new else "same_hub"][-1] or code == 0      # all are inside
    journal = restore_journal.load()
    if code == 99 and not journal.abandoning:       # killed before the mark: nothing was changed, so it goes on
        rc, said = _say(command.resume)
        assert rc == 0, said
        stopped.restored()
        return
    if code == 99:
        rc, said = _say(command.resume)
        assert rc == 1 and "restore --abandon" in said
        rc, said = _say(command.abandon)
        assert rc == 0, said
    _as_before(stopped)


# ---------------------------------------------------------------- the files alone

@pytest.fixture
def host(monkeypatch, tmp_path):
    """The roots with the backup's files staged, and the journal beside them."""
    monkeypatch.setattr(restore_journal, "path", lambda: tmp_path / "restore-journal.xml")
    made = _roots(monkeypatch, tmp_path)
    _archive_of(made, DUMP)
    restore_files.prepare(_journal("verified"), _manifest(), made.work, with_host_files=True)
    return made


def test_a_leftover_pending_key_file_goes_with_the_abandon(host):
    restore_files.apply(_journal())
    for name, old in OLD.items():       # as a write killed before its rename leaves them
        (host.etc / name).write_bytes(old)
        os.chmod(host.etc / name, 0o644 if name == "cert.pem" else 0o640)    # the mode recorded as prior
        (host.etc / f"{name}.conversion-pending").write_bytes(NEW[name])
    restore_files.undo(_journal())
    assert {n: (host.etc / n).read_bytes() for n in OLD} == OLD
    assert not list(host.etc.glob("*.conversion-pending"))


def test_owner_and_mode_are_given_back_when_the_content_is_equal(host, monkeypatch):
    cert = host.etc / "cert.pem"
    cert.write_bytes(NEW["cert.pem"])
    cert.chmod(0o600)
    others = [g for g in os.getgroups() if g != os.getegid()]     # a group the file can be moved to
    assert others
    restore_files.apply(_journal())
    assert cert.stat().st_mode & 0o7777 == 0o644
    os.chown(cert, -1, others[0])
    monkeypatch.setattr(restore_files, "_as_root", lambda: True)    # to itself, which needs no root
    restore_files.undo(_journal())
    assert cert.stat().st_mode & 0o7777 == 0o600 and cert.stat().st_gid == os.getegid()


def test_a_mixed_pair_is_not_bound_and_keeps_the_copies(host):
    restore_files.apply(_journal())
    (host.etc / "key.pem").write_bytes(OLD["key.pem"])
    with pytest.raises(restore_journal.Refused) as refused:
        restore_files.apply(_journal("rebound"))
    assert refused.value.code == "mixed" and "key.pem" in refused.value.message
    assert restore_files._own_folder().exists()


@pytest.mark.parametrize("begun", [False, True])
def test_database_xml_staged_by_an_earlier_release_is_not_written(host, begun):
    live = host.etc / DATABASE_XML
    live.parent.mkdir()
    live.write_bytes(b"live")
    entries = restore_files._load()
    number = len(entries)    # the earlier release's entry, after this one's
    (restore_files._own_folder() / "staged" / str(number)).write_bytes(b"backup")
    entry = {"root": ETC, "path": DATABASE_XML, "sha256": hashlib.sha256(b"backup").hexdigest(), "prior": ""}
    if begun:       # it had written the file before it stopped
        (restore_files._own_folder() / "prior" / str(number)).write_bytes(b"live")
        live.write_bytes(b"backup")
        entry.update(prior="present", prior_sha256=hashlib.sha256(b"live").hexdigest(), prior_uid=str(os.geteuid()),
                     prior_gid=str(os.getegid()), prior_mode=str(0o640))
    restore_files._save([*entries, entry])
    restore_files.apply(_journal())
    assert live.read_bytes() == b"live"


def test_a_journal_without_the_new_fields_reads_as_neither(tmp_path):
    journal = restore_journal.Journal("s", "c", dm.ENTERPRISE_PG, "c", 2, "spool", "spool_restore",
                                      "spool_before_restore", "rebound", host_files=True, abandoning=True)
    path = tmp_path / "restore-journal.xml"
    restore_journal.save(journal, path)
    assert restore_journal.load(path) == journal
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace(' abandoning="True"', ""), encoding="utf-8")    # as the parent commit wrote it
    assert restore_journal.load(path) == replace(journal, abandoning=False)
    path.write_text(text.replace(' abandoning="True"', "").replace(' host_files="True"', ""), encoding="utf-8")
    assert restore_journal.load(path) == replace(journal, abandoning=False, host_files=False)


def test_the_confirmation_names_every_kind_of_file_it_replaces():
    said = command._HOST_FILES_LINE
    for kind in ("certificate and its key (cert.pem, key.pem)", "setup code", "setup lockout", "trusted computers",
                 "certificate request keys", "mTLS files", "(database.xml) stay as they are"):
        assert kind in said

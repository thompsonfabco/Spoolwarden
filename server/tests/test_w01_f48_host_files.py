"""F48: --with-host-files on database restore offers cert.pem and key.pem with safety checks and undo."""
from __future__ import annotations

import contextlib
import datetime
import functools
import hashlib
import os
import zipfile
from dataclasses import replace
from types import SimpleNamespace
from xml.sax.saxutils import quoteattr

import pytest

from spoolwarden import __version__, datastore_mode as dm, safe_fs
from spoolwarden.backup import policy
from spoolwarden.enterprise.store.restore import bound_run, command, situation
from spoolwarden.enterprise.store.restore import files as restore_files
from spoolwarden.enterprise.store.restore import journal as restore_journal
from spoolwarden.import_adapters import core

ETC, STATE, WEB, STATION = (name for name, _ in policy.roots())  # archive root names
DUMP = b"dump"  # synthetic database dump payload
CUTOVER = "0f8fad5b-d9cb-469f-a165-70867728950e"  # synthetic installation cutover id


@pytest.fixture
def host(monkeypatch, tmp_path):
    """Temporary four roots, journal authority folder, and work folder."""
    monkeypatch.setattr(restore_journal, "_move", lambda *a, **k: None)    # the record is a stand-in: nothing to hold
    folders = {name: tmp_path / "host" / name for name in (ETC, STATE, WEB, STATION)}
    for folder in folders.values():
        folder.mkdir(parents=True)
    authority, work = tmp_path / "authority", tmp_path / "work"
    authority.mkdir()
    work.mkdir()
    source = core.Source(folders[ETC], folders[STATE], folders[WEB], tmp_path / "inventory", tmp_path / "backups")
    monkeypatch.setattr(policy, "roots", lambda: list(folders.items()))
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    monkeypatch.setattr(restore_journal, "path", lambda: authority / "restore-journal.xml")
    return SimpleNamespace(roots=folders, own=authority / restore_files.FOLDER, work=work, tmp=tmp_path)


@functools.cache
def real_pair(name: str) -> dict[str, bytes]:
    """A real certificate and its key, the same ones for the same name: only a pair that loads is restored."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    return {"cert.pem": cert.public_bytes(serialization.Encoding.PEM),
            "key.pem": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption())}


def _journal(phase: str = "swapped", start: str = CUTOVER) -> restore_journal.Journal:
    return restore_journal.Journal(hashlib.sha256(DUMP).hexdigest(), CUTOVER, dm.ENTERPRISE_PG, start, 2, "spool",
                                   "spool_restore", "spool_before_restore", phase)


def _manifest() -> SimpleNamespace:
    return SimpleNamespace(sha256=hashlib.sha256(DUMP).hexdigest())


def _write_archive(dest, members: dict[tuple[str, str], bytes], *, bootstrap: set[tuple[str, str]] | None = None,
                   unlisted: tuple[tuple[str, str], ...] = (), dump: bytes = DUMP) -> None:
    def file_line(root: str, path: str, data: bytes) -> str:
        return (f'<file root={quoteattr(root)} path={quoteattr(path)} sha256="{hashlib.sha256(data).hexdigest()}" '
                f'size="{len(data)}" mode="0777" owner="nobody" group="nogroup"/>')

    boot = bootstrap or set()
    held = "".join(file_line(root, path, data) for (root, path), data in members.items())
    boot_xml = "".join(file_line(root, path, data) for (root, path), data in members.items() if (root, path) in boot)
    kept_xml = "".join(file_line(root, path, data) for (root, path), data in members.items()
                       if (root, path) not in boot and (root, path) not in unlisted)
    manifest = (f'<spoolwarden-backup format="{policy.FORMAT}" kit="{__version__}"><modules><module name="enterprise"/>'
                f'</modules><files>{held}</files><bootstrap-files>{boot_xml}</bootstrap-files>'
                f'<kept-files>{kept_xml}</kept-files>'
                f'<enterprise-db mode="{dm.ENTERPRISE_PG}" cutover-id="{CUTOVER}" '
                f'sha256="{hashlib.sha256(dump).hexdigest()}" size="{len(dump)}"/></spoolwarden-backup>')
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("manifest.xml", manifest)
        zf.writestr("enterprise/spoolwarden.dump", dump)
        for (root, path), data in members.items():
            zf.writestr(f"files/{root}/{path}", data)


@pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")
def test_default_leaves_host_files_untouched(host):
    (host.roots[ETC] / "config.xml").write_bytes(b"old-cfg")
    (host.roots[ETC] / "cert.pem").write_bytes(real_pair("old")["cert.pem"])
    (host.roots[ETC] / "key.pem").write_bytes(real_pair("old")["key.pem"])
    _write_archive(
        host.work / restore_files.ARCHIVE,
        {(ETC, "config.xml"): b"new-cfg", (ETC, "cert.pem"): real_pair("new")["cert.pem"], (ETC, "key.pem"): real_pair("new")["key.pem"]},
        bootstrap={(ETC, "config.xml"), (ETC, "cert.pem"), (ETC, "key.pem")},
    )
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    restore_files.apply(_journal())
    assert (host.roots[ETC] / "config.xml").read_bytes() == b"new-cfg"
    assert (host.roots[ETC] / "cert.pem").read_bytes() == real_pair("old")["cert.pem"]
    assert (host.roots[ETC] / "key.pem").read_bytes() == real_pair("old")["key.pem"]


@pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")
def test_with_host_files_restores_cert_and_key_with_undo(host):
    cert = host.roots[ETC] / "cert.pem"
    key = host.roots[ETC] / "key.pem"
    cert.write_bytes(real_pair("old")["cert.pem"])
    key.write_bytes(real_pair("old")["key.pem"])
    os.chmod(cert, 0o644)
    os.chmod(key, 0o640)
    _write_archive(
        host.work / restore_files.ARCHIVE,
        {(ETC, "config.xml"): b"new-cfg", (ETC, "cert.pem"): real_pair("new")["cert.pem"], (ETC, "key.pem"): real_pair("new")["key.pem"]},
        bootstrap={(ETC, "config.xml"), (ETC, "cert.pem"), (ETC, "key.pem")},
    )
    restore_files.prepare(_journal("verified"), _manifest(), host.work, with_host_files=True)
    restore_files.apply(_journal())
    assert cert.read_bytes() == real_pair("new")["cert.pem"] and key.read_bytes() == real_pair("new")["key.pem"]
    assert cert.stat().st_mode & 0o7777 == 0o644  # table mode, not archive 0777
    assert key.stat().st_mode & 0o7777 == 0o640   # table mode, not archive 0777
    restore_files.undo(_journal())
    assert cert.read_bytes() == real_pair("old")["cert.pem"] and key.read_bytes() == real_pair("old")["key.pem"]
    assert not host.own.exists()


@pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")
@pytest.mark.parametrize("present_host", [{}, {(ETC, "cert.pem"): b"c"}, {(ETC, "key.pem"): b"k"}])
def test_prepare_refuses_when_host_files_absent(host, present_host):
    members = {(ETC, "config.xml"): b"new-cfg", **present_host}
    _write_archive(host.work / restore_files.ARCHIVE, members, bootstrap=set(members))
    with pytest.raises(restore_journal.Refused) as refused:
        restore_files.prepare(_journal("verified"), _manifest(), host.work, with_host_files=True)
    assert refused.value.code == "host_files"
    assert not host.own.exists()


@pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")
@pytest.mark.parametrize("bad_kind", ["symlink", "directory", "hardlink"])
def test_prepare_refuses_unsafe_host_file_target(host, bad_kind):
    cert = host.roots[ETC] / "cert.pem"
    key = host.roots[ETC] / "key.pem"
    key.write_bytes(real_pair("old")["key.pem"])
    if bad_kind == "symlink":
        other = host.tmp / "elsewhere.pem"
        other.write_bytes(b"target")
        cert.symlink_to(other)
    elif bad_kind == "directory":
        cert.mkdir()
    else:
        cert.write_bytes(real_pair("old")["cert.pem"])
        os.link(cert, host.tmp / "cert-hardlink.pem")
    _write_archive(
        host.work / restore_files.ARCHIVE,
        {(ETC, "cert.pem"): real_pair("new")["cert.pem"], (ETC, "key.pem"): real_pair("new")["key.pem"]},
        bootstrap={(ETC, "cert.pem"), (ETC, "key.pem")},
    )
    with pytest.raises(restore_journal.Refused) as refused:
        restore_files.prepare(_journal("verified"), _manifest(), host.work, with_host_files=True)
    assert refused.value.code == "files"
    assert not host.own.exists()


def _open_command(monkeypatch, tmp_path) -> None:
    """The restore command opened for the test, with the host and the database hub replaced."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(command, "RESTORE_COMMAND_OPEN", True)
    monkeypatch.setattr(command.demo, "is_on", lambda: False)
    monkeypatch.setattr(command, "database_hub", lambda: True)
    monkeypatch.setattr(command.leftovers, "remove", lambda: None)
    monkeypatch.setattr(command.leftovers, "work_folder", lambda: contextlib.nullcontext(work))
    monkeypatch.setattr(command.restore_flow, "_take_job_password", lambda _p: None)
    monkeypatch.setattr(command.conversion_freeze, "_handled", lambda _fn: contextlib.nullcontext())
    monkeypatch.setattr(command, "parse_dump_manifest",
                        lambda _el: SimpleNamespace(mode=dm.ENTERPRISE_PG, cutover_id=CUTOVER,
                                                    sha256=hashlib.sha256(DUMP).hexdigest()))
    monkeypatch.setattr(command.dm, "read_mode", lambda: SimpleNamespace(mode=dm.ENTERPRISE_PG, record=None))
    monkeypatch.setattr(command.conninfo, "load_config", lambda: SimpleNamespace(mode="local"))
    monkeypatch.setattr(command.key_check, "check_key", lambda _manifest: None)


def test_command_refuses_with_host_files_when_pair_missing(monkeypatch, tmp_path):
    zip_path = tmp_path / "backup.zip"
    _write_archive(zip_path, {(ETC, "config.xml"): b"cfg", (ETC, "cert.pem"): b"cert"},
                   bootstrap={(ETC, "config.xml"), (ETC, "cert.pem")})
    _open_command(monkeypatch, tmp_path)
    said: list[str] = []  # captured command output
    rc, opened = command.restore(zip_path, yes=True, ask=lambda _p: "", out=said.append, with_host_files=True)
    assert rc == 1 and opened is None
    assert any("key.pem" in line for line in said)


def test_confirmed_shows_host_files_line_when_enabled():
    said: list[str] = []  # captured confirmation lines
    found = SimpleNamespace(host="h", created="c", kit="k", summary=lambda: {"files": 2})
    assert command._confirmed(None, found, yes=True, lost=False, ask=lambda _p: "", out=said.append,
                              with_host_files=True)
    assert command._HOST_FILES_LINE in said


@pytest.mark.parametrize("restores_cert", [True, False])
def test_resume_skips_own_certificate_notice_when_restoring_cert(monkeypatch, host, restores_cert):
    said: list[str] = []  # captured resume lines
    monkeypatch.setattr(command, "_unfinished_restore", lambda: None)
    monkeypatch.setattr(command, "_step", lambda _word, run_word: run_word)    # the facts are not read here
    # a new machine stopped between `finish` and `_forget`: the journal is there, the staged state is gone
    restore_journal.save(replace(_journal("rebound", start=""), host_files=restores_cert))
    monkeypatch.setattr(command.bound_run, "resume", lambda _connect: ["finished"])
    monkeypatch.setattr(command, "_certificate_lines", lambda: ["own certificate"])
    monkeypatch.setattr(command, "_with_services_stopped", lambda step, _run, out: [out(x) for x in step()] and 0)
    monkeypatch.setattr(command.leftovers, "remove", lambda: None)
    assert command.resume(out=said.append) == 0
    assert said == (["finished"] if restores_cert else ["finished", "own certificate"])


def test_command_refuses_host_files_left_off_the_lists_before_services_stop(monkeypatch, tmp_path):
    zip_path = tmp_path / "backup.zip"
    pair = ((ETC, "cert.pem"), (ETC, "key.pem"))  # in <files> only
    _write_archive(zip_path, {(ETC, "config.xml"): b"cfg", pair[0]: b"cert", pair[1]: b"key"},
                   bootstrap={(ETC, "config.xml")}, unlisted=pair)
    _open_command(monkeypatch, tmp_path)
    said: list[str] = []  # captured command output
    stopped: list[bool] = []  # one entry per time the services would be stopped
    monkeypatch.setattr(command, "_with_services_stopped", lambda *_a: stopped.append(True) or 0)
    rc, _ = command.restore(zip_path, yes=True, ask=lambda _p: "", out=said.append, with_host_files=True)
    assert rc == 1 and not stopped
    assert any("cert.pem, key.pem" in line for line in said)


def test_command_disaster_restore_passes_both_flags(monkeypatch, tmp_path):
    zip_path = tmp_path / "backup.zip"
    members = {(ETC, "cert.pem"): b"cert", (ETC, "key.pem"): b"key"}
    _write_archive(zip_path, members, bootstrap=set(members))
    _open_command(monkeypatch, tmp_path)
    passed: list[dict] = []  # keyword arguments the restore was started with
    monkeypatch.setattr(command.bound_run, "start", lambda *_a, **kw: passed.append(kw) or ["restored"])
    monkeypatch.setattr(command, "_with_services_stopped", lambda step, _run, _out: step() and 0)
    rc, _ = command.restore(zip_path, yes=True, ask=lambda _p: "restore", out=lambda _line: None,
                            disaster=True, with_host_files=True)
    assert rc == 0
    assert passed == [{"disaster": True, "with_host_files": True}]


def test_restore_new_stages_with_host_files(monkeypatch, tmp_path):
    class Staged(Exception):
        """Raised by the replaced `prepare`: the test ends there."""

    current = SimpleNamespace(execute=lambda _q: SimpleNamespace(fetchone=lambda: None),
                              close=lambda: None)  # a database not bound yet
    passed: list[dict] = []  # keyword arguments `prepare` was given
    journals: list = []  # the journal `prepare` was given

    def prepare(journal, *_a, **kw):
        journals.append(journal)
        passed.append(kw)
        raise Staged

    monkeypatch.setattr(restore_files, "prepare", prepare)
    monkeypatch.setattr(restore_files, "_ask_archive", lambda: None)    # the machine's stores are not asked here
    monkeypatch.setattr(restore_files.dm, "transition_lock", contextlib.nullcontext)
    monkeypatch.setattr(restore_files.dm, "read_mode", lambda: SimpleNamespace(
        record=SimpleNamespace(mode=dm.ENTERPRISE_PG, generation=1)))
    monkeypatch.setattr(restore_files.restore_journal, "load", lambda *_a, **_k: None)
    monkeypatch.setattr(restore_files, "_admit_new", lambda _manifest, _state: None)
    monkeypatch.setattr(restore_files, "_cutover", lambda _journal: CUTOVER)
    monkeypatch.setattr(restore_files.bound_run, "_services_stopped", lambda: None)
    monkeypatch.setattr(restore_files.conninfo, "load_config", lambda: SimpleNamespace(dbname="spool"))
    monkeypatch.setattr(restore_files.swap, "database_names", lambda _admin: set())
    manifest = SimpleNamespace(sha256=_manifest().sha256, cutover_id=CUTOVER)
    with pytest.raises(Staged):
        restore_files.restore_new(lambda _db, _auto: current, tmp_path / "dump", manifest, tmp_path,
                                  with_host_files=True)
    assert passed == [{"with_host_files": True}]
    assert journals[0].host_files


def test_confirmed_says_nothing_of_host_files_without_the_flag():
    said: list[str] = []  # captured confirmation lines
    found = SimpleNamespace(host="h", created="c", kit="k", summary=lambda: {"files": 2})
    assert command._confirmed(None, found, yes=True, lost=False, ask=lambda _p: "", out=said.append,
                              with_host_files=False)
    assert command._HOST_FILES_LINE not in said


@pytest.mark.parametrize("flag", [True, False])
def test_command_new_machine_names_own_certificate_only_without_the_flag(monkeypatch, tmp_path, flag):
    zip_path = tmp_path / "backup.zip"
    members = {(ETC, "cert.pem"): b"cert", (ETC, "key.pem"): b"key"}
    _write_archive(zip_path, members, bootstrap=set(members))
    _open_command(monkeypatch, tmp_path)
    monkeypatch.setattr(command.dm, "read_mode", lambda: SimpleNamespace(mode=dm.LEGACY_SPLIT))
    monkeypatch.setattr(command, "_certificate_lines", lambda: ["own certificate"])
    monkeypatch.setattr(command.files, "restore_new", lambda *_a, **_kw: ["restored"])
    ended: list[str] = []  # the closing lines of the restore
    monkeypatch.setattr(command, "_with_services_stopped", lambda step, _run, _out: ended.extend(step()) or 0)
    said: list[str] = []  # captured command output
    rc, _ = command.restore(zip_path, yes=True, ask=lambda _p: "", out=said.append, with_host_files=flag)
    assert rc == 0
    assert ("own certificate" in said) is not flag
    assert ("own certificate" in ended) is not flag


def test_command_confirmation_says_host_files_are_replaced(monkeypatch, tmp_path):
    zip_path = tmp_path / "backup.zip"
    members = {(ETC, "cert.pem"): b"cert", (ETC, "key.pem"): b"key"}
    _write_archive(zip_path, members, bootstrap=set(members))
    _open_command(monkeypatch, tmp_path)
    monkeypatch.setattr(command, "_with_services_stopped", lambda *_a: 0)
    said: list[str] = []  # captured command output
    rc, _ = command.restore(zip_path, yes=True, ask=lambda _p: "", out=said.append, with_host_files=True)
    assert rc == 0
    assert command._HOST_FILES_LINE in said


def test_bound_start_stages_and_records_host_files(monkeypatch, host):
    class Staged(Exception):
        """Raised by the replaced `prepare`: the test ends there."""

    passed: list[dict] = []  # keyword arguments `prepare` was given
    journals: list = []  # the journal `prepare` was given

    def prepare(journal, *_a, **kw):
        journals.append(restore_journal.load())  # as written to disk
        passed.append(kw)
        raise Staged

    admin = SimpleNamespace(close=lambda: None)  # admin connection stand-in
    record = SimpleNamespace(mode=dm.ENTERPRISE_PG, cutover_id=CUTOVER, generation=2, database_name="spool",
                             epoch=1)  # the bound installation
    monkeypatch.setattr(bound_run.dm, "transition_lock", contextlib.nullcontext)
    monkeypatch.setattr(bound_run.dm, "read_mode", lambda: SimpleNamespace(record=record))
    monkeypatch.setattr(bound_run, "_drains_excluded", contextlib.nullcontext)
    monkeypatch.setattr(bound_run, "_admit", lambda *_a, **_kw: 0)
    monkeypatch.setattr(bound_run.swap, "database_names", lambda _admin: set())
    monkeypatch.setattr(bound_run.swap, "abandon", lambda *_a, **_kw: None)
    monkeypatch.setattr(bound_run.bound_live, "capture", lambda *_a, **_kw: {})
    monkeypatch.setattr(bound_run.bound_live, "read_devices", lambda *_a: None)
    monkeypatch.setattr(situation, "row", lambda *_a, **_kw: None)     # there are no databases to read or mark
    monkeypatch.setattr(bound_run.marks, "put", lambda *_a: None)
    monkeypatch.setattr(bound_run.files, "prepare", prepare)
    manifest = SimpleNamespace(sha256=_manifest().sha256, cutover_id=CUTOVER)
    with pytest.raises(Staged):
        bound_run.start(lambda _db, _auto: admin, host.work / "dump", manifest, host.work, with_host_files=True)
    assert passed == [{"with_host_files": True}]
    assert journals[0].host_files


def test_require_host_files_refuses_a_pair_listed_but_not_held(tmp_path):
    pair = {(ETC, "cert.pem"): b"cert", (ETC, "key.pem"): b"key"}
    archive = tmp_path / "backup.zip"
    _write_archive(archive, pair, bootstrap=set(pair))
    with pytest.raises(restore_journal.Refused) as refused:
        restore_files.require_host_files(archive, SimpleNamespace(files=[]))
    assert refused.value.code == "host_files"


def _bound_stand_ins(monkeypatch) -> None:
    """`bound_run.resume` and `abandon` with the database, the locks and the journal recheck replaced."""
    record = SimpleNamespace(epoch=1)  # the installation record
    monkeypatch.setattr(situation, "look", lambda _connect: None)    # there are no databases to read
    monkeypatch.setattr(situation, "decide", lambda _seen: SimpleNamespace(bound=False))
    monkeypatch.setattr(situation, "row", lambda *_a, **_kw: None)
    monkeypatch.setattr(bound_run.marks, "is_bound", lambda *_a: False)
    monkeypatch.setattr(bound_run.marks, "put", lambda *_a: None)
    monkeypatch.setattr(bound_run.dm, "transition_lock", contextlib.nullcontext)
    monkeypatch.setattr(bound_run.dm, "read_mode", lambda: SimpleNamespace(record=record))
    monkeypatch.setattr(bound_run, "_drains_excluded", contextlib.nullcontext)
    monkeypatch.setattr(bound_run, "_services_stopped", lambda: None)
    monkeypatch.setattr(bound_run.restore_journal, "recheck", lambda *_a: None)
    monkeypatch.setattr(bound_run.restore_journal, "abandon_steps", lambda *_a, **_kw: None)
    monkeypatch.setattr(bound_run.swap, "database_names", lambda _admin: set())
    monkeypatch.setattr(bound_run.swap, "open_database", lambda *_a: None)
    monkeypatch.setattr(bound_run.swap, "abandon", lambda *_a, **_kw: None)
    monkeypatch.setattr(bound_run.datastore_rebind, "bind_above", lambda *_a, **_kw: None)
    monkeypatch.setattr(bound_run.bound_live, "fence", lambda *_a: None)
    for proof in ("_proven_swapped", "_proven_bound", "_proven_abandoned"):     # no databases here
        monkeypatch.setattr(bound_run, proof, lambda *_a: None)


@pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")
@pytest.mark.parametrize("backup_db", [b'<database host="127.0.0.1" port="5544"/>',
                                       b'<database host="db.example.test" port="5432"/>'], ids=["port", "remote"])
@pytest.mark.parametrize("end", ["resume", "abandon"])
def test_the_live_database_settings_are_never_written(monkeypatch, host, backup_db, end):
    live = b'<database host="127.0.0.1" port="5433"/>'  # this Hub's own settings
    settings = host.roots[ETC] / "enterprise" / "database.xml"
    settings.parent.mkdir()
    settings.write_bytes(live)
    members = {(ETC, "cert.pem"): real_pair("new")["cert.pem"], (ETC, "key.pem"): real_pair("new")["key.pem"],
               (ETC, "enterprise/database.xml"): backup_db}
    _write_archive(host.work / restore_files.ARCHIVE, members, bootstrap=set(members))
    restore_files.prepare(_journal("verified"), _manifest(), host.work, with_host_files=True)
    restore_files.apply(_journal())
    assert settings.read_bytes() == live
    assert (host.roots[ETC] / "cert.pem").read_bytes() == real_pair("new")["cert.pem"]
    restore_journal.save(replace(_journal(), done=True, host_files=True))
    _bound_stand_ins(monkeypatch)
    admin = SimpleNamespace(close=lambda: None)  # admin connection stand-in
    getattr(bound_run, end)(lambda _db, _auto: admin)
    assert settings.read_bytes() == live

"""F48: --with-host-files on database restore offers cert.pem and key.pem with safety checks and undo."""
from __future__ import annotations

import contextlib
import hashlib
import os
import zipfile
from types import SimpleNamespace
from xml.sax.saxutils import quoteattr

import pytest

from spoolwarden import __version__, datastore_mode as dm, safe_fs
from spoolwarden.backup import policy
from spoolwarden.enterprise.store.restore import command
from spoolwarden.enterprise.store.restore import files as restore_files
from spoolwarden.enterprise.store.restore import journal as restore_journal
from spoolwarden.import_adapters import core

ETC, STATE, WEB, STATION = (name for name, _ in policy.roots())  # archive root names
DUMP = b"dump"  # synthetic database dump payload
CUTOVER = "0f8fad5b-d9cb-469f-a165-70867728950e"  # synthetic installation cutover id


@pytest.fixture
def host(monkeypatch, tmp_path):
    """Temporary four roots, journal authority folder, and work folder."""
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


def _journal(phase: str = "swapped", start: str = CUTOVER) -> restore_journal.Journal:
    return restore_journal.Journal(hashlib.sha256(DUMP).hexdigest(), CUTOVER, dm.ENTERPRISE_PG, start, 2, "spool",
                                   "spool_restore", "spool_before_restore", phase)


def _manifest() -> SimpleNamespace:
    return SimpleNamespace(sha256=hashlib.sha256(DUMP).hexdigest())


def _write_archive(dest, members: dict[tuple[str, str], bytes], *, bootstrap: set[tuple[str, str]] | None = None,
                   unlisted: tuple[tuple[str, str], ...] = ()) -> None:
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
                f'sha256="{hashlib.sha256(DUMP).hexdigest()}" size="{len(DUMP)}"/></spoolwarden-backup>')
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("manifest.xml", manifest)
        zf.writestr("enterprise/spoolwarden.dump", DUMP)
        for (root, path), data in members.items():
            zf.writestr(f"files/{root}/{path}", data)


@pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")
def test_default_leaves_host_files_untouched(host):
    (host.roots[ETC] / "config.xml").write_bytes(b"old-cfg")
    (host.roots[ETC] / "cert.pem").write_bytes(b"old-cert")
    (host.roots[ETC] / "key.pem").write_bytes(b"old-key")
    _write_archive(
        host.work / restore_files.ARCHIVE,
        {(ETC, "config.xml"): b"new-cfg", (ETC, "cert.pem"): b"new-cert", (ETC, "key.pem"): b"new-key"},
        bootstrap={(ETC, "config.xml"), (ETC, "cert.pem"), (ETC, "key.pem")},
    )
    restore_files.prepare(_journal("verified"), _manifest(), host.work)
    assert not restore_files.restores_certificate()
    restore_files.apply(_journal())
    assert (host.roots[ETC] / "config.xml").read_bytes() == b"new-cfg"
    assert (host.roots[ETC] / "cert.pem").read_bytes() == b"old-cert"
    assert (host.roots[ETC] / "key.pem").read_bytes() == b"old-key"


@pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")
def test_with_host_files_restores_cert_and_key_with_undo(host):
    cert = host.roots[ETC] / "cert.pem"
    key = host.roots[ETC] / "key.pem"
    cert.write_bytes(b"old-cert")
    key.write_bytes(b"old-key")
    os.chmod(cert, 0o644)
    os.chmod(key, 0o640)
    _write_archive(
        host.work / restore_files.ARCHIVE,
        {(ETC, "config.xml"): b"new-cfg", (ETC, "cert.pem"): b"new-cert", (ETC, "key.pem"): b"new-key"},
        bootstrap={(ETC, "config.xml"), (ETC, "cert.pem"), (ETC, "key.pem")},
    )
    restore_files.prepare(_journal("verified"), _manifest(), host.work, with_host_files=True)
    assert restore_files.restores_certificate()
    restore_files.apply(_journal())
    assert cert.read_bytes() == b"new-cert" and key.read_bytes() == b"new-key"
    assert cert.stat().st_mode & 0o7777 == 0o644  # table mode, not archive 0777
    assert key.stat().st_mode & 0o7777 == 0o640   # table mode, not archive 0777
    restore_files.undo(_journal())
    assert cert.read_bytes() == b"old-cert" and key.read_bytes() == b"old-key"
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
    key.write_bytes(b"old-key")
    if bad_kind == "symlink":
        other = host.tmp / "elsewhere.pem"
        other.write_bytes(b"target")
        cert.symlink_to(other)
    elif bad_kind == "directory":
        cert.mkdir()
    else:
        cert.write_bytes(b"old-cert")
        os.link(cert, host.tmp / "cert-hardlink.pem")
    _write_archive(
        host.work / restore_files.ARCHIVE,
        {(ETC, "cert.pem"): b"new-cert", (ETC, "key.pem"): b"new-key"},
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
    monkeypatch.setattr(command.dm, "read_mode", lambda: SimpleNamespace(mode=dm.ENTERPRISE_PG))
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
def test_resume_skips_own_certificate_notice_when_restoring_cert(monkeypatch, restores_cert):
    said: list[str] = []  # captured resume lines
    monkeypatch.setattr(command, "_unfinished_restore", lambda: None)
    monkeypatch.setattr(command.restore_journal, "load", lambda *_a, **_k: object())
    monkeypatch.setattr(command.files, "is_new_machine", lambda _journal: True)
    monkeypatch.setattr(command.files, "restores_certificate", lambda: restores_cert)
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

    def prepare(*_a, **kw):
        passed.append(kw)
        raise Staged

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


def test_confirmed_says_nothing_of_host_files_without_the_flag():
    said: list[str] = []  # captured confirmation lines
    found = SimpleNamespace(host="h", created="c", kit="k", summary=lambda: {"files": 2})
    assert command._confirmed(None, found, yes=True, lost=False, ask=lambda _p: "", out=said.append,
                              with_host_files=False)
    assert command._HOST_FILES_LINE not in said


def test_a_host_file_kept_under_a_seal_is_not_counted_as_restored(monkeypatch):
    entries = [{"root": ETC, "path": "cert.pem", "prior": "kept"}]  # never written by `apply`
    monkeypatch.setattr(restore_files, "_load", lambda: entries)
    assert not restore_files.restores_certificate()

"""F48, sixth round (D659): a store file that is gone holds nothing, the certificate and its key are one item that never
loses the owner's working pair, a bad pair in the backup is left out, and each printed way on ends. The Hubs and their
stand-ins are those of test_w01_f48_abandon and test_w01_f48_r5."""
from __future__ import annotations

import contextlib
import datetime
import os
import re
import shutil
import sqlite3
from pathlib import Path

import pytest

import test_w01_f48_abandon as hubs
import test_w01_f48_r5 as r5
from spoolwarden import safe_fs
from spoolwarden.enterprise.store import activation_archive, conversion_seals
from spoolwarden.enterprise.store.restore import command, situation, swap
from spoolwarden.enterprise.store.restore import files as restore_files
from spoolwarden.enterprise.store.restore import journal as restore_journal
from test_w01_f48_abandon import new_machine, same_hub    # noqa: F401 - fixtures
from test_w01_f48_host_files import DUMP, ETC, STATE, _write_archive, real_pair
from test_w01_f48_r5 import every_kind, hub, unbegun      # noqa: F401 - fixtures

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]

PAIR = r5.PAIR      # the certificate and its key, by name
DATABASE = "inventory-health.sqlite3"    # a store of the install that is a database
STOPS = range(1, 101)    # every change of a new-machine restore up to past the archiving of its stores
_UNBOTHERED = "stand-in"    # the text of a stop made by a test


def _typed(said: str):
    """The word the owner was told to type, as printed."""
    words = re.findall(r"`sudo spoolwarden restore --(resume|abandon)`", said)
    assert words, said
    return getattr(command, words[-1])


def _stop_once(monkeypatch, owner, name: str, when=lambda *a: True) -> None:
    hubs._raise_once(monkeypatch, owner, name, restore_journal.Refused("files", _UNBOTHERED), when)


def _other_cert(key_pem: bytes) -> bytes:
    """A new certificate for the same key, as an owner's renewal makes it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization

    key = serialization.load_pem_private_key(key_pem, None)
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "renewed for the same key")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM)


def _beside_pair(made, suffix: str) -> dict[str, bytes | None]:
    return {name: r5._read(made.host.etc / f"{name}.{suffix}") for name in PAIR}


# ---------------------------------------------------------------- a store file that is gone, after a stop anywhere

def _unclean_database(path: Path) -> None:
    """A database as an unclean stop leaves it: its row is in the -wal only."""
    scratch = path.parent / "making"
    scratch.mkdir()
    conn = sqlite3.connect(scratch / path.name)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (v)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("INSERT INTO t VALUES ('own row')")
        conn.commit()
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(scratch / (path.name + suffix), path.parent / (path.name + suffix))
    finally:
        conn.close()
        shutil.rmtree(scratch)


@pytest.mark.parametrize("case", ["opened", "removed", "folder", "link"])
@pytest.mark.parametrize("unbegun,point", [("new_machine", point) for point in STOPS], indirect=["unbegun"])
def test_a_store_file_that_changes_after_a_stop_never_holds_the_abandon(unbegun, point, case):
    made = unbegun
    state = made.host.roots[STATE]
    database, log, token = state / DATABASE, state / "events" / "log", made.host.etc / "github_token"
    _unclean_database(database)
    code = r5._restore_killed_at(made.start, point)
    assert code in (0, 99)
    if code == 0 or restore_journal.load() is None:
        return
    listed = (restore_files._own_folder() / conversion_seals.JOURNAL).exists()    # the stores were listed
    removed: list[Path] = []
    if case == "opened":      # a program opens and closes it: SQLite takes the -wal and -shm away
        if database.exists():
            with contextlib.closing(sqlite3.connect(database)) as conn:
                conn.execute("SELECT count(*) FROM t").fetchone()
    elif case == "removed":
        for path in (log, token):
            if path.exists():
                path.unlink()
                removed.append(path)
    else:
        for path in (log, token):
            if path.parent.is_dir():
                path.unlink(missing_ok=True)
                if case == "folder":
                    path.mkdir()
                else:
                    path.symlink_to(made.host.tmp / "nowhere")
    rc, said = hubs._say(command.abandon)
    for _ in range(3):      # each thing in a file's place is named in turn; the advice is followed to the letter
        if rc == 0:
            break
        found = re.search(r"(?:folder at |^error: )(\S+?)(?:,| was changed|:)", said, re.M)
        assert found and ("move it aside" in said or "a link" in said), said
        Path(found[1]).rename(made.host.tmp / f"aside-{_}")
        rc, said = hubs._say(_typed(said) if "`sudo" in said else command.abandon)
    assert rc == 0, said
    assert restore_journal.load() is None
    with contextlib.closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT v FROM t").fetchall() == [("own row",)]
    for path in removed if listed else ():    # the archive gives it back, or it is said by name
        assert path.is_file() or str(path) in said, (path, said)


@pytest.mark.parametrize("unbegun", ["new_machine"], indirect=True)
def test_an_abandon_brings_a_database_back_with_its_log(unbegun, monkeypatch):
    database = unbegun.host.roots[STATE] / DATABASE
    _unclean_database(database)
    _stop_once(monkeypatch, restore_files, "check_restored")    # its store was archived by then
    with pytest.raises(restore_journal.Refused):
        unbegun.start()
    assert not database.exists() and not database.with_name(DATABASE + "-wal").exists()
    rc, said = hubs._say(command.abandon)
    assert rc == 0, said
    with contextlib.closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT v FROM t").fetchall() == [("own row",)]


@pytest.mark.parametrize("unbegun", ["new_machine"], indirect=True)
def test_the_log_and_index_of_a_database_are_not_files_of_their_own(unbegun, monkeypatch):
    database = unbegun.host.roots[STATE] / DATABASE
    _unclean_database(database)
    _stop_once(monkeypatch, activation_archive, "move_sources")    # listed, nothing moved
    with pytest.raises(restore_journal.Refused):
        unbegun.start()
    with contextlib.closing(sqlite3.connect(database)) as conn:    # closing it takes the -wal and -shm away
        conn.execute("SELECT count(*) FROM t").fetchone()
    rc, said = hubs._say(command.abandon)
    assert rc == 0, said
    assert "-wal" not in said and "-shm" not in said, said


# ---------------------------------------------------------------- the certificate and its key, one item

def _owner_changes(made, how: str) -> dict[str, bytes]:
    """The owner makes a working pair of their own, from whatever is there."""
    key_path = made.host.etc / "key.pem"
    if how == "renewed" or not key_path.exists():
        for name, data in real_pair("owner").items():
            (made.host.etc / name).write_bytes(data)
    else:       # a certificate for the key that is there
        (made.host.etc / "cert.pem").write_bytes(_other_cert(key_path.read_bytes()))
    return r5._pair_now(made)


def _between_the_writes(monkeypatch, made, word: str) -> None:
    """A stop after the certificate was written and before its key was."""
    _stop_once(monkeypatch, restore_files.conversion_files, "write", lambda _fd, name, *_a: name == "key.pem")
    if word == "resume":
        with pytest.raises(restore_journal.Refused):
            made.start()
    else:
        assert hubs._say(command.abandon)[0] == 1


@pytest.mark.parametrize("how", ["renewed", "same_key"])
@pytest.mark.parametrize("when", ["before_placed", "between", "placed"])
@pytest.mark.parametrize("word", ["resume", "abandon"])
@pytest.mark.parametrize("unbegun", ["same_hub", "new_machine"], indirect=True)
def test_the_owners_working_pair_works_at_the_end(unbegun, monkeypatch, word, when, how):
    made = unbegun
    if when == "before_placed":
        _stop_once(monkeypatch, restore_files, "_apply_pair")
    elif when == "placed":
        _stop_once(monkeypatch, restore_files, "check_restored")
    if when != "between":
        with pytest.raises(restore_journal.Refused):
            made.start()
    elif word == "resume":
        _between_the_writes(monkeypatch, made, "resume")
    else:       # between the two writes of the abandon: placed first, then given back half
        _stop_once(monkeypatch, restore_files, "check_restored")
        with pytest.raises(restore_journal.Refused):
            made.start()
        _between_the_writes(monkeypatch, made, "abandon")
    theirs = _owner_changes(made, how)
    works = not restore_files._pair_fault(made.host.etc / "cert.pem", made.host.etc / "key.pem")
    assert works
    rc, said = hubs._say(getattr(command, word))
    assert rc == 0, said
    assert r5._pair_now(made) == theirs
    if word == "abandon" and when == "before_placed":
        return    # the restore never touched the pair: there is nothing of its own to keep beside it
    wanted = hubs.OLD if word == "abandon" else hubs.NEW
    suffix = "before-restore" if word == "abandon" else "from-backup"
    assert _beside_pair(made, suffix) == {name: wanted[name] for name in PAIR}, said
    assert all(str(made.host.etc / f"{name}.{suffix}") in said for name in PAIR), said


@pytest.mark.parametrize("word", ["resume", "abandon"])
def test_removing_both_is_accepted_and_said(hub, monkeypatch, word):
    for name in PAIR:
        (hub.host.etc / name).unlink()
    rc, said = hubs._say(getattr(command, word))
    assert rc == 0, said
    assert r5._pair_now(hub) == {name: None for name in PAIR} and "they stay removed" in said


@pytest.mark.parametrize("word", ["resume", "abandon"])
def test_advice_for_a_broken_pair_says_both_may_be_removed_and_that_ends(hub, word):
    (hub.host.etc / "key.pem").write_bytes(real_pair("owner")["key.pem"])
    rc, said = hubs._say(getattr(command, word))
    assert rc == 1 and "or remove both" in said, said
    for name in PAIR:
        (hub.host.etc / name).unlink()
    rc, said = hubs._say(_typed(said))
    assert rc == 0, said


@pytest.mark.parametrize("word", ["resume", "abandon"])
def test_the_names_of_kept_files_are_said_by_the_last_run_too(hub, monkeypatch, word):
    for name, data in real_pair("owner").items():
        (hub.host.etc / name).write_bytes(data)
    (hub.host.etc / "setup_lockout.xml").write_bytes(b"since")
    _stop_once(monkeypatch, restore_journal, "release")
    assert hubs._say(getattr(command, word))[0] == 1
    assert not restore_files._own_folder().exists()
    rc, said = hubs._say(getattr(command, word))
    assert rc == 0, said
    assert str(hub.host.etc / "setup_lockout.xml") in said and "cert.pem" in said, said
    assert not restore_files._closing_path().exists()


def test_the_last_run_looks_at_the_pair_again(hub, monkeypatch):
    _stop_once(monkeypatch, restore_journal, "release")
    assert hubs._say(command.resume)[0] == 1
    (hub.host.etc / "key.pem").write_bytes(real_pair("owner")["key.pem"])
    rc, said = hubs._say(command.resume)
    assert rc == 0 and "does not belong" in said, said


# ---------------------------------------------------------------- a pair in the backup that cannot be used

def _encrypted(pair: dict[str, bytes]) -> dict[str, bytes]:
    from cryptography.hazmat.primitives import serialization

    key = serialization.load_pem_private_key(pair["key.pem"], None)
    return {"cert.pem": pair["cert.pem"],
            "key.pem": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.BestAvailableEncryption(b"secret"))}


def _weak() -> dict[str, bytes]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(65537, 1024)
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "weak")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    return {"cert.pem": cert.public_bytes(serialization.Encoding.PEM),
            "key.pem": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption())}


BAD = {    # what the backup holds -> the words that name it
    "other_key": (lambda: {"cert.pem": real_pair("a")["cert.pem"], "key.pem": real_pair("b")["key.pem"]},
                  "does not belong to the certificate"),
    "encrypted": (lambda: _encrypted(real_pair("a")), "is encrypted with a password"),
    "weak": (_weak, "is too weak"),
    "order": (lambda: {"cert.pem": real_pair("ca")["cert.pem"] + real_pair("a")["cert.pem"],
                       "key.pem": real_pair("a")["key.pem"]}, "does not start with the Hub's own certificate"),
}


@pytest.mark.parametrize("kind", list(BAD))
@pytest.mark.parametrize("own", [True, False])
@pytest.mark.parametrize("unbegun", ["same_hub", "new_machine"], indirect=True)
def test_a_bad_pair_of_the_backup_is_left_out_and_said(unbegun, monkeypatch, own, kind):
    made = unbegun
    make, words = BAD[kind]
    members = {(ETC, name): data for name, data in make().items()}
    members.update({item: f"backup {item[1]}".encode() for item in r5.FILES})
    dump = DUMP if made.new else (made.host.tmp / "d.dump").read_bytes()
    _write_archive(made.host.work / restore_files.ARCHIVE, members, bootstrap=set(members), dump=dump)
    if not own:
        for name in PAIR:
            (made.host.etc / name).unlink()
    lines = "\n".join(made.start())
    assert words in lines and "are not restored" in lines, lines
    assert ("keeps its own pair" in lines) == own and ("goes on without one" in lines) != own
    assert r5._pair_now(made) == {name: hubs.OLD[name] if own else None for name in PAIR}
    assert r5._read(made.host.etc / "config.xml") == b"backup config.xml"


def test_a_chain_that_starts_with_the_hubs_own_certificate_loads(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.write_bytes(real_pair("a")["cert.pem"] + real_pair("ca")["cert.pem"])
    key.write_bytes(real_pair("a")["key.pem"])
    assert restore_files._pair_fault(cert, key) == ""


# ---------------------------------------------------------------- a folder where a file belongs

PLACES = [*r5.FILES, *((ETC, name) for name in PAIR)]    # every host file of the restore


@pytest.mark.parametrize("item", PLACES, ids=[path for _root, path in PLACES])
@pytest.mark.parametrize("word", ["resume", "abandon"])
def test_a_folder_in_a_files_place_is_named_with_the_way_on(hub, word, item):
    path = r5._at(hub, item)
    path.unlink(missing_ok=True)
    path.mkdir(parents=True)
    rc, said = hubs._say(getattr(command, word))
    assert rc == 1 and f"there is a folder at {path}" in said and "move it aside" in said, said
    path.rename(hub.host.tmp / "aside")
    rc, said = hubs._say(_typed(said))
    if rc and item[1] in PAIR:     # half a pair is left: the copies named go to the two paths, as printed
        copies = re.search(r": (\S+) for the certificate, (\S+) for the key\)", said)
        assert copies, said
        shutil.copyfile(copies[1], hub.host.etc / "cert.pem")
        shutil.copyfile(copies[2], hub.host.etc / "key.pem")
        rc, said = hubs._say(_typed(said))
    assert rc == 0, said


# ---------------------------------------------------------------- the parts that keep newer files

@pytest.mark.parametrize("unbegun", ["same_hub", "new_machine"], indirect=True)
def test_a_file_changed_before_it_was_placed_stays_and_no_half_copy_is_left(unbegun, monkeypatch):
    made = unbegun
    path = made.host.etc / "setup_code"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"own setup code")

    def later(_fd, name, *_a) -> bool:    # the write of this file, after its prior copy was taken
        return name == "setup_code"

    _stop_once(monkeypatch, restore_files.conversion_files, "write", later)
    with pytest.raises(restore_journal.Refused):
        made.start()
    path.write_bytes(b"changed before it was placed")
    pending = path.with_name(restore_files.conversion_files.pending_name(path.name))
    pending.write_bytes(b"half a copy of the backup's")
    rc, said = hubs._say(command.resume)
    assert rc == 0, said
    assert path.read_bytes() == b"changed before it was placed" and not pending.exists()


@pytest.mark.parametrize("unbegun", ["same_hub", "new_machine"], indirect=True)
def test_a_folder_the_owner_removed_is_not_made_again(unbegun, monkeypatch):
    made = unbegun
    folder = made.host.etc / "mtls"
    folder.mkdir()
    (folder / "ca.pem").write_bytes(b"own ca")
    _stop_once(monkeypatch, restore_files, "check_restored")
    with pytest.raises(restore_journal.Refused):
        made.start()
    shutil.rmtree(folder)
    rc, said = hubs._say(command.abandon)
    assert rc == 0, said
    assert not folder.exists()


def test_a_new_machine_whose_record_has_an_epoch_is_not_taken_for_bound(unbegun_new, monkeypatch):
    made = unbegun_new
    _stop_once(monkeypatch, restore_files, "_bind_new")
    with pytest.raises(restore_journal.Refused):
        made.start()
    assert restore_journal.load().phase == "rebound"
    restore_files.dm.read_mode().record.epoch = 3    # an install whose record had one before the restore
    rc, said = hubs._say(command.abandon)
    assert rc == 0, said


@pytest.fixture
def unbegun_new(epg, tmp_path, monkeypatch):
    made = hubs._clean_install(epg, tmp_path, monkeypatch)
    made.new = True
    yield made
    hubs._drop_databases(made.raw, *made.names)


@pytest.mark.parametrize("words", [("abandon",), ("resume", "abandon")], ids=["abandon only", "both"])
def test_services_left_stopped_name_the_way_on(monkeypatch, tmp_path, words):
    note = tmp_path / "restore-journal"    # a journal is there, so the services are not started
    note.write_bytes(b"x")
    monkeypatch.setattr(restore_journal, "path", lambda: note)
    monkeypatch.setattr(situation, "decide_now", lambda *_a: situation.Decision(words))
    said: list[str] = []    # the lines the owner was shown
    assert command._start_services(lambda argv: pytest.fail("the services were started"), said.append)
    assert set(re.findall(r"restore --(resume|abandon)", said[0])) == set(words), said

"""F48, fifth round: what changed after a file was put in its place is newer and stays, the certificate pair is judged as
a pair, and every stopped restore or abandon has a way on. The Hubs and their stand-ins are those of
test_w01_f48_abandon; the databases are real PostgreSQL ones."""
from __future__ import annotations

import contextlib
import datetime
import functools
import os
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import test_w01_f48_abandon as hubs
from spoolwarden import safe_fs
from spoolwarden.enterprise.store import activation_archive, conversion_seals
from spoolwarden.enterprise.store.restore import bound_live, bound_run, command, marks, swap
from spoolwarden.enterprise.store.restore import files as restore_files
from spoolwarden.enterprise.store.restore import journal as restore_journal
from test_w01_f48_abandon import new_machine, same_hub    # noqa: F401 - fixtures
from test_w01_f48_host_files import ETC, STATE, STATION, WEB, _write_archive

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]

# every kind of host file but the certificate pair: (root, path), none of them in a store's folder
FILES = [(ETC, "config.xml"), (ETC, "setup_code"), (ETC, "setup_lockout.xml"), (ETC, "trusted-computers.xml"),
         (ETC, "cert-request.key"), (ETC, "mtls/ca.pem"), (STATE, "kept-state.xml"), (WEB, "session.xml"),
         (STATION, "station.conf")]
PAIR = ("cert.pem", "key.pem")    # the certificate and its key
HUB_FILES = [(STATE, "events/log"), (STATE, "events/events-outbox.xml"), (ETC, "setup_lockout.xml")]    # a Hub writes
OWN = (ETC, "setup_code")    # the one of them the Hub has before the restore too
# Every 12th step of a restore, numbered from 1; each range ends past the last one, which the test of it asserts.
SWEEP = {"same_hub": range(1, 182, 12), "new_machine": range(1, 902, 12)}


@functools.cache
def _pair(name: str) -> dict[str, bytes]:
    """A real certificate and its key."""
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


@pytest.fixture(autouse=True)
def every_kind(monkeypatch):
    """The backup holds every kind of host file and a real certificate pair; the Hub holds another real pair."""
    members = {(ETC, name): data for name, data in _pair("backup").items()}    # what the backup holds
    members.update({item: f"backup {item[1]}".encode() for item in FILES})

    def archive_of(host, dump: bytes) -> None:
        _write_archive(host.work / restore_files.ARCHIVE, members, bootstrap=set(members), dump=dump)

    roots = hubs._roots    # the four roots with the old pair

    def with_own(monkeypatch_, tmp_path):
        host = roots(monkeypatch_, tmp_path)
        (host.roots[OWN[0]] / OWN[1]).write_bytes(b"own setup code")
        return host

    monkeypatch.setattr(hubs, "_roots", with_own)
    monkeypatch.setattr(hubs, "_archive_of", archive_of)
    for name, data in _pair("before").items():
        monkeypatch.setitem(hubs.OLD, name, data)
    for name, data in _pair("backup").items():
        monkeypatch.setitem(hubs.NEW, name, data)
    monkeypatch.setitem(hubs.NEW, "config.xml", b"backup config.xml")


def _at(hub, item) -> Path:
    return hub.host.roots[item[0]] / item[1]


def _read(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def _pair_now(hub) -> dict[str, bytes | None]:
    return {name: _read(hub.host.etc / name) for name in PAIR}


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _reach(monkeypatch, hub, state: str) -> None:
    """From the fixture's stop ("rebound", nothing bound) on to another state of the journal."""
    if state == "rebound":
        return
    lost = restore_journal.Refused("binding", "stand-in")
    if state == "abandon":      # everything given back, stopped at the scratch database
        hubs._raise_once(monkeypatch, swap, "_drop", lost)
        assert hubs._say(command.abandon)[0] == 1 and restore_journal.load().abandoning
        return
    if state == "done":         # bound and noted, stopped before the copies went
        hubs._raise_once(monkeypatch, restore_files, "finish", lost)
    elif hub.new:               # the first record is written, the journal does not say so yet
        bind = restore_files._bind_new
        left = [True]    # emptied once the stop happened

        def bind_then_stop(connect, journal):
            bind(connect, journal)
            if left:
                left.clear()
                raise lost

        monkeypatch.setattr(restore_files, "_bind_new", bind_then_stop)
    else:
        hubs._raise_once(monkeypatch, bound_live, "fence", lost)
    assert hubs._say(command.resume)[0] == 1
    journal = restore_journal.load()
    assert journal.phase == "rebound" and journal.done == (state == "done")


@pytest.fixture(params=["same_hub", "new_machine"])
def hub(request):
    made = request.getfixturevalue(request.param)    # the Hub with a restore stopped at "rebound"
    made.new = request.param == "new_machine"
    return made


def _touch(hub, change: str) -> dict[Path, bytes | None]:
    """A change, removal or addition of every kind of file; what each place then holds."""
    after: dict[Path, bytes | None] = {}
    for item in FILES:
        path = _at(hub, item)
        if change == "changed":
            _write(path, b"since " + item[1].encode())
        elif change == "removed":
            path.unlink(missing_ok=True)
        else:    # a file of nobody's beside it
            path = path.with_name(path.name + ".own")
            _write(path, b"added")
        after[path] = _read(path)
    return after


@pytest.mark.parametrize("change", ["changed", "removed", "added"])
@pytest.mark.parametrize("state, word", [("rebound", "resume"), ("rebound", "abandon"), ("bound", "resume"),
                                         ("done", "resume"), ("abandon", "abandon")])
def test_what_changed_since_it_was_put_in_place_stays_and_is_named(hub, monkeypatch, state, word, change):
    _reach(monkeypatch, hub, state)
    had = {_at(hub, item): _read(_at(hub, item)) for item in FILES}    # as the stop left them
    after = _touch(hub, change)
    rc, said = hubs._say(getattr(command, word))
    assert rc == 0, said
    assert restore_journal.load() is None and not restore_files._own_folder().exists()
    for path, data in after.items():
        if change == "added":
            assert _read(path) == b"added"
        elif state == "abandon" or word == "resume":    # the file was in its place: the newer one stays
            assert _read(path) == data, path
            assert str(path) in said or data == had[path], (path, said)
        else:    # an abandon from "rebound": the restored file was changed or removed, so it stays so
            assert _read(path) == data and (str(path) in said or data is None), (path, said)


@pytest.mark.parametrize("state", ["bound", "rebound"])
def test_once_bound_only_resume_goes_on_and_it_ends(hub, monkeypatch, state):
    """The three cases of the review: a cleared lockout, a file back at its earlier bytes, the old pair put back."""
    _reach(monkeypatch, hub, state)
    (hub.host.etc / "setup_lockout.xml").unlink()
    for name, data in hubs.OLD.items():
        (hub.host.etc / name).write_bytes(data)
    if state == "bound":
        rc, said = hubs._say(command.abandon)
        assert rc == 1 and "restore --resume" in said
    rc, said = hubs._say(command.resume)
    assert rc == 0, said
    assert not (hub.host.etc / "setup_lockout.xml").exists() and _pair_now(hub) == hubs.OLD
    assert "setup_lockout.xml" in said and "are not the backup's pair" in said


def _change_pair(hub, how: str) -> None:
    other = _pair("renewed")    # the owner's own renewal
    names = {"renewed": PAIR, "cert": ("cert.pem",), "key": ("key.pem",), "old": PAIR, "gone": ("key.pem",)}[how]
    for name in names:
        if how == "gone":
            (hub.host.etc / name).unlink()
        else:
            (hub.host.etc / name).write_bytes(hubs.OLD[name] if how == "old" else other[name])


def _follow(hub, said: str, word: str) -> str:
    """The printed advice, to the letter: the two named copies onto the two named paths, then the named command."""
    cert, key = hub.host.etc / "cert.pem", hub.host.etc / "key.pem"
    assert (f"the key {key} does not belong to the certificate {cert}" in said or f"{key} is missing" in said), said
    found = re.search(r": (\S+) for the certificate, (\S+) for the key\)", said)
    assert found and f"`sudo spoolwarden restore --{word}`" in said, said
    shutil.copyfile(found[1], cert)
    shutil.copyfile(found[2], key)
    rc, after = hubs._say(getattr(command, word))
    assert rc == 0, after
    return after


@pytest.mark.parametrize("how", ["renewed", "cert", "key", "old", "gone"])
@pytest.mark.parametrize("state, word", [("rebound", "resume"), ("bound", "resume"), ("done", "resume"),
                                         ("rebound", "abandon"), ("abandon", "abandon")])
def test_the_certificate_pair_is_judged_as_a_pair(hub, monkeypatch, state, word, how):
    _reach(monkeypatch, hub, state)
    _change_pair(hub, how)
    rc, said = hubs._say(getattr(command, word))
    wanted = hubs.OLD if word == "abandon" else {name: hubs.NEW[name] for name in PAIR}
    # an abandon puts the old file back beside a replaced one, unless it had given both back already
    broken = how in ("cert", "key", "gone")
    if broken:
        assert rc == 1, said
        assert restore_journal.load() is not None and restore_files._own_folder().exists()    # the copies stay
        assert hubs._say(getattr(command, word))[0] == 1    # the next run looks again
        _follow(hub, said, word)
        assert _pair_now(hub) == wanted
    else:
        assert rc == 0, said
        expected = hubs.OLD if how == "old" else _pair("renewed")
        assert _pair_now(hub) == expected
        assert (f"are not {'the pair from before' if word == 'abandon' else 'the backup'}" in said) == (
            expected != wanted), said
    assert restore_journal.load() is None


def _hub_writes(hub) -> dict[Path, bytes]:
    """What a running Hub writes."""
    written = {_at(hub, item): b"the Hub wrote " + item[1].encode() for item in HUB_FILES}
    for path, data in written.items():
        _write(path, data)
    return written


@pytest.mark.parametrize("stop", ["drop", "copies", "bound_check"])
def test_a_late_stopped_abandon_ends_after_the_hub_ran(hub, monkeypatch, stop):
    lost = restore_journal.Refused("files", "stand-in")
    owner, name = {"drop": (swap, "_drop"), "copies": (restore_files, "finish"),
                   "bound_check": (bound_run, "_proven_abandoned")}[stop]
    hubs._raise_once(monkeypatch, owner, name, lost)
    assert hubs._say(command.abandon)[0] == 1
    written = _hub_writes(hub)
    if hub.new and stop == "drop":    # the archive folder's new name was noted
        noted = ET.parse(restore_files._own_folder() / conversion_seals.JOURNAL).getroot().get("renamed")
        assert noted and (activation_archive.ARCHIVE / noted).is_dir()
    rc, said = hubs._say(command.abandon)
    assert rc == 0, said
    assert {path: _read(path) for path in written} == written
    assert str(hub.host.etc / "setup_lockout.xml") in said
    assert not hub.new or str(_at(hub, HUB_FILES[0])) in said and str(activation_archive.ARCHIVE) in said


@pytest.mark.parametrize("stop", ["drop", "seals"])    # after the stores got their name back, or before
def test_a_file_the_hub_removed_is_not_brought_back_by_a_second_abandon(hub, monkeypatch, stop):
    owner, name = (conversion_seals, "remove") if stop == "seals" and hub.new else (swap, "_drop")
    hubs._raise_once(monkeypatch, owner, name, restore_journal.Refused("files", "stand-in"))
    assert hubs._say(command.abandon)[0] == 1
    gone = [_at(hub, OWN), *([_at(hub, HUB_FILES[0])] if hub.new else [])]    # both were there before the restore
    for path in gone:
        path.unlink()
    rc, said = hubs._say(command.abandon)
    assert rc == 0, said
    assert not any(path.exists() for path in gone)
    assert all(str(path) in said for path in gone), said


def test_a_store_file_written_before_it_was_given_back_stays(new_machine, monkeypatch):
    log = new_machine.host.roots[STATE] / "events" / "log"
    hubs._raise_once(monkeypatch, restore_files.conversion_files, "write",
                     restore_journal.Refused("files", "stand-in"), lambda _fd, name, *_a: name == "log")
    assert hubs._say(command.abandon)[0] == 1 and not log.exists()
    _write(log, b"the Hub wrote this")
    rc, said = hubs._say(command.abandon)
    assert rc == 0, said
    assert log.read_bytes() == b"the Hub wrote this" and str(log) in said


def test_the_backups_content_written_after_an_abandon_gave_a_file_back_stays(hub, monkeypatch):
    _reach(monkeypatch, hub, "abandon")
    for item in FILES:
        _write(_at(hub, item), f"backup {item[1]}".encode())
    rc, said = hubs._say(command.abandon)
    assert rc == 0, said
    for item in FILES:
        assert _read(_at(hub, item)) == f"backup {item[1]}".encode() and str(_at(hub, item)) in said, item


@pytest.mark.parametrize("change", ["changed", "removed"])
@pytest.mark.parametrize("word", ["resume", "abandon"])
@pytest.mark.parametrize("unbegun", ["same_hub", "new_machine"], indirect=True)
def test_a_change_after_the_files_were_placed_and_before_the_bind_stays(unbegun, monkeypatch, word, change):
    """The journal still says "swapped": `apply` runs again and passes over what is noted as in place."""
    hubs._raise_once(monkeypatch, restore_files, "check_restored", restore_journal.Refused("files", "stand-in"))
    with pytest.raises(restore_journal.Refused):
        unbegun.start()
    assert restore_journal.load().phase == "swapped"
    after = _touch(unbegun, change)
    rc, said = hubs._say(getattr(command, word))
    assert rc == 0, said
    for path, data in after.items():
        assert _read(path) == data, path
        assert str(path) in said or (data is None and word == "abandon"), (path, said)


@pytest.mark.parametrize("stopped,point", [(kind, point) for kind, points in hubs.KILL_POINTS.items()
                                           for point in points], indirect=["stopped"])
def test_an_abandon_killed_anywhere_ends_after_the_hub_wrote(stopped, point):
    code = hubs._abandon_killed_at(point)
    assert code in (0, 99)
    if code == 0 or restore_journal.load() is None:
        return
    written = _hub_writes(stopped)
    rc, said = hubs._say(command.abandon)
    assert rc == 0, said
    assert {path: _read(path) for path in written} == written
    assert restore_journal.load() is None and not restore_files._own_folder().exists()


stopped = hubs.stopped    # the fixture the sweep above parametrizes


def test_a_new_restore_over_a_begun_abandon_names_only_the_abandon(hub, monkeypatch):
    _reach(monkeypatch, hub, "abandon")
    with pytest.raises(restore_journal.Refused) as refused:
        bound_run._none_unfinished()
    assert "restore --abandon" in refused.value.message and "--resume" not in refused.value.message


def test_something_else_where_a_store_folder_goes_is_moved_aside_as_told(new_machine, monkeypatch):
    events = new_machine.host.roots[STATE] / "events"
    assert not events.exists()
    events.write_bytes(b"not a folder")
    rc, said = hubs._say(command.abandon)
    assert rc == 1 and f"{events} was changed" in said and "move it aside" in said, said
    events.rename(new_machine.host.tmp / "aside")
    rc, said = hubs._say(command.abandon)
    assert rc == 0, said
    assert (events / "log").read_bytes() == b"own"


def _restore_killed_at(start, point: int) -> int:
    """The restore in a child process that dies before its `point`th change; 0 when it ran to its end."""
    child = os.fork()
    if child:
        return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    code = 70    # the child fell over
    try:
        seen = [0]    # changes begun so far

        def counted(real):
            def call(*args, **kwargs):
                seen[0] += 1
                if seen[0] == point:
                    os._exit(99)
                return real(*args, **kwargs)
            if real in os.supports_dir_fd:
                os.supports_dir_fd.add(call)
            return call

        for name in ("unlink", "remove", "replace", "rename", "rmdir", "mkdir"):
            setattr(os, name, counted(getattr(os, name)))
        swap._rename, swap._drop = counted(swap._rename), counted(swap._drop)
        start()
        code = 0
    finally:
        os._exit(code)


@pytest.fixture
def unbegun(request, epg, tmp_path, monkeypatch):
    make = {"same_hub": hubs._bound_hub, "new_machine": hubs._clean_install}[request.param]    # before the restore
    made = make(epg, tmp_path, monkeypatch)
    made.new = request.param == "new_machine"
    yield made
    hubs._drop_databases(made.raw, *made.names[1:], *([made.names[0]] if made.new else []))


@pytest.mark.parametrize("unbegun,point", [(kind, point) for kind, points in SWEEP.items() for point in points],
                         indirect=["unbegun"])
def test_a_restore_killed_anywhere_ends_whole(unbegun, point):
    hub = unbegun
    code = _restore_killed_at(hub.start, point)
    assert code in (0, 99)
    assert point != SWEEP["new_machine" if hub.new else "same_hub"][-1] or code == 0    # all are inside
    resumed = code == 0
    if code == 99 and restore_journal.load() is not None:
        journal = restore_journal.load()
        if hub.new and journal.phase == "rebound":
            with contextlib.closing(hub.raw("postgres", True)) as admin:
                bound = marks.is_bound(admin, journal.live_db, journal.restore_id)
            if bound:     # the stand-in record died with the child, whether or not the journal says done
                restore_files._bind_new(hub.raw, journal)
        rc, said = hubs._say(command.resume)
        resumed = rc == 0
        if not resumed:
            rc, said = hubs._say(command.abandon)
            assert rc == 0, said
    assert restore_journal.load() is None
    pair = _pair_now(hub)
    assert pair in (hubs.OLD, {name: hubs.NEW[name] for name in PAIR})
    restored = pair != hubs.OLD
    assert not resumed or restored
    for item in FILES:
        before = b"own setup code" if item == OWN else None
        assert _read(_at(hub, item)) == (f"backup {item[1]}".encode() if restored else before), item
    assert hubs._is_old(hub.raw, hub.names[0]) == (not restored)

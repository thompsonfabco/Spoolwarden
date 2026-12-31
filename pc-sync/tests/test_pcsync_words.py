"""The texts of a run about a Hub's answer are plain (no Python class, dictionary, hash or page of HTML, no control
characters), an answer of a wrong shape is one line, a build copy that cannot be removed is not written later, and a
damaged note of a change of folder ends no run with an error."""
import http.client
import json
import shutil
import ssl
import types

import pytest

import test_orca_sync as orca_sync
from sw_sync import client, store, sync, sync_io
from test_both_studios import STAMP, T0, _build, _live, _log, _run, _sec, _state, _zip, Client2, two  # noqa: F401
from test_pcsync_move import _change, _setup
from test_cli import _link, _main, paths, srv  # noqa: F401
from test_cli import _respond, _studio_closed  # noqa: F401
from test_pcsync_older_version import _kept
from test_pcsync_owed import BETA_KEY, HOUR, STABLE_KEY, _stopped_change

HOSTILE = "Hub\x1b]0;own\x07\r\nFAKE line\u202e end"  # as a faulty Hub could send
PAGE = b"<html><body>Bad Gateway</body></html>"       # an answer that is a page, not JSON


def _refusal(status, body):
    with pytest.raises(client.ApiError) as caught:
        client.Client._result(status, body, False)
    return caught.value


@pytest.mark.parametrize("status,body,code,words", [
    (502, PAGE, "http_502", client.STATUS_WORDS[502]),
    (418, b"", "http_418", client.NO_WORDS),
    (400, json.dumps({"code": {"a": 1}, "message": ["x"]}).encode(), "http_400", client.STATUS_WORDS[400]),
    (400, json.dumps({"code": "c", "message": "\x07\u202e"}).encode(), "c", client.STATUS_WORDS[400]),
    (409, json.dumps({"code": "c", "message": "The Hub's own words."}).encode(), "c", "The Hub's own words."),
    (502, json.dumps({"code": "\u200b", "message": "\u200b \u2060"}).encode(), "http_502", client.STATUS_WORDS[502]),
])
def test_a_refusal_is_told_in_the_hubs_words_or_in_plain_ones(status, body, code, words):
    error = _refusal(status, body)
    assert (error.code, error.message) == (code, words)


def test_a_state_that_is_no_object_is_refused(monkeypatch):
    c = client.Client({"host": "h", "fp": "a" * 64}, None)
    monkeypatch.setattr(c, "_request", lambda *a, **k: ["x"])
    for ask in (c.state, c.pairing_state, c.info):
        with pytest.raises(client.ApiError, match="not an object"):
            ask()


def test_the_other_pcs_id_is_cleaned(two):  # noqa: F811
    stable, beta, dirs = two
    c = Client2({**_state(stable), "owner": HOSTILE})
    assert _run(c, stable, dirs, [beta]) == "other_pc"
    assert f"sync PC is device {client.hub_text(HOSTILE)})" in _log(dirs) and "\x1b" not in _log(dirs)


@pytest.mark.parametrize("sent", [{"a": "b"}, "f" * 64])
def test_the_hubs_hash_of_an_upload_is_never_printed_and_kept_only_as_text(two, sent):  # noqa: F811
    stable, beta, dirs = two
    c = Client2({**_state(stable), "live_hash": None})
    c.hash_override["live"] = sent
    _run(c, stable, dirs, [beta])
    log = _log(dirs)
    assert sync_io.load_state(dirs)["uploaded"]["live"]["server"] == (sent if isinstance(sent, str) else None)
    assert str(sent) not in log and _live(stable) not in log
    assert ("differs from this PC's" in log) == isinstance(sent, str)


@pytest.mark.parametrize("raised,said", [
    (client.Offline("could not reach the Hub (no address)"), "could not reach the Hub (no address)"),
    (ValueError("Invalid header value b'x'"), "PC Sync could not make the request"),
])
def test_a_heartbeat_that_fails_names_no_python_class(tmp_path, raised, said):
    dirs = store.data_dirs(tmp_path)
    dirs.ensure()
    c = Client2({})
    c.fail["heartbeat"] = raised
    sync.report_failure(dirs, c, "error_crash")
    assert _log(dirs).rstrip().endswith(f"heartbeat not sent: {said}")


def _refuse_removal(patch, folder):
    """`folder` cannot be removed, as with a file in it open: rmtree raises, or leaves it when told to ignore errors."""
    real = shutil.rmtree

    def rmtree(path, ignore_errors=False, **kw):
        if store.plain_path(path) != folder:  # Windows names it with the long-path prefix
            return real(path, ignore_errors=ignore_errors, **kw)
        if not ignore_errors:
            raise PermissionError(13, "Permission denied", str(folder / "left.json"))
    patch.setattr(shutil, "rmtree", rmtree)


def test_a_change_of_folder_waits_for_a_build_copy_that_cannot_be_removed(tmp_path):
    folders, dirs, c = _setup(tmp_path)
    held = sync_io.held_dir(_sec(dirs, STABLE_KEY))
    held.mkdir(parents=True)
    (held / "left.json").write_text("{}", encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        _refuse_removal(patch, held)
        with pytest.raises(PermissionError, match="left.json"):
            _change(folders, dirs, c)
    assert "moving" in sync_io.load_state(dirs)
    _change(folders, dirs, c, now=T0 + HOUR * 3)
    assert "moving" not in sync_io.load_state(dirs) and not held.exists()


def test_an_install_whose_old_build_copy_cannot_be_removed_lists_none(two):  # noqa: F811
    stable, beta, dirs = two
    sec = _sec(dirs)
    held = sync_io.held_dir(sec)
    held.mkdir(parents=True)
    (held / "left.json").write_text("{}", encoding="utf-8")
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    with pytest.MonkeyPatch.context() as patch:
        _refuse_removal(patch, held)
        assert _run(c, stable, dirs, [beta]) == "installed"
    rec = sync_io.load_state(sec)
    assert rec["installed"]["stamp"] == STAMP and rec["differing"] == []
    assert "copies for apply-updates could not be replaced: " in _log(dirs) and "left.json" in _log(dirs)


GONE = "<gone>"  # a damage value that takes the field out
DAMAGE = [  # what a hand or a fault can leave in the note: {field: its value}
    {"backups": "x"}, {"backups": ["x"]}, {"backups": {"old": "", "new": 5}}, {"backups": {"old": [1], "new": [".."]}},
    {"backups": {"old": {"a": "../b"}, "new": {}}}, {"old": ""}, {"old": {"variant": 3}}, {"dest": ""}, {"dest": 7},
    {"dest": "../x"}, {"old_key": GONE}, {"old_key": ""}, {"old_key": 7}, {"old_key": "Foreign-1"},
    {"old_moved": GONE}, {"old_moved": "yes"}, {"from": 4}, {"snapshot": "no"}, {"marked": 1},
]


@pytest.mark.parametrize("at", ["noted", "old moved", "end"])
@pytest.mark.parametrize("damage", DAMAGE, ids=repr)
def test_a_damaged_note_is_finished_and_backups_stay_under_their_folder(tmp_path, damage, at):
    folders, dirs, c = _setup(tmp_path)
    before = _kept(dirs)
    _stopped_change(dirs, folders["old"], folders["new"], T0 + HOUR, at)
    st = sync_io.load_state(dirs)
    for key, value in damage.items():
        if value == GONE:
            del st["moving"][key]
        else:
            st["moving"][key] = value
    sync_io.save_state(dirs, st)
    if damage.get("dest") == damage.get("old_key") == "Foreign-1":
        # "old moved" stops before the state write. Stable still wins the tie with the two foreign fields.
        # At "end" the note can name Foreign, but the old records have already moved and must stay put.
        saved = sync_io.load_state(dirs)
        assert saved["folder"]["key"] == (BETA_KEY if at == "end" else STABLE_KEY)
        job = sync_io.read_note(dirs, saved, T0 + HOUR * 2)
        assert job["old_moved"] == (at == "end")
        assert job["dest"] == job["old_key"] == ("Foreign-1" if at == "end" else STABLE_KEY)
    _change(folders, dirs, c)
    assert "moving" not in sync_io.load_state(dirs)
    assert not (dirs.base / "folders" / "Foreign-1").exists()
    assert _kept(dirs) == {"backups": before[f"folders/{BETA_KEY}/backups"],
                           f"folders/{STABLE_KEY}/backups": before["backups"]}


@pytest.mark.parametrize("note", [{}, "", 0, {"new": {"key": 3}}, {"new": {"key": "../x"}}])
def test_a_note_that_cannot_be_used_is_dropped_with_one_line(tmp_path, note):
    folders, dirs, c = _setup(tmp_path)
    sync_io.save_state(dirs, {**sync_io.load_state(dirs), "moving": note})
    for i in (2, 3):
        _run(c, folders["old"], dirs, [folders["new"]], now=T0 + HOUR * i)
    assert "moving" not in sync_io.load_state(dirs)
    assert _log(dirs).count("does not name the new folder; dropped") == 1


NUMBER, TEXT, LIST, TABLE = 5, "x", [1], {"a": 1}   # one value of each type
NOT_TEXT, NOT_TABLE = (NUMBER, LIST, TABLE), (NUMBER, TEXT, LIST)  # not of a text or table field
WRONG = {   # {field of the Hub's state: the values of a type that field does not have}
    "live_hash": NOT_TEXT, "system_hash": NOT_TEXT, "orca_live_hash": NOT_TEXT, "orca_system_hash": NOT_TEXT,
    "installed": NOT_TABLE, "installed_trees": NOT_TABLE, "installed_trees.base": NOT_TABLE,
    "installed_trees.orca": NOT_TABLE, "accepted_updates": NOT_TABLE, "build": NOT_TABLE,
    "build.stamp": (NUMBER, LIST, TABLE, "s\nFAKE", ""), "build.live_hash": NOT_TEXT,
    "build.orca_live_hash": NOT_TEXT, "owner": NOT_TEXT, "you": NOT_TEXT, "installed_trees.later": (NUMBER,),
    "later": (LIST,),
}


@pytest.mark.parametrize("role", ["auto", "secondary"])
@pytest.mark.parametrize("field,value", [(f, v) for f, values in WRONG.items() for v in values], ids=repr)
def test_a_value_of_a_wrong_type_stops_only_what_needs_it(tmp_path, field, value, role):
    folders, orca, dirs = orca_sync.env.__wrapped__(tmp_path)
    live, _, olive, _ = orca_sync._hashes(folders, orca)
    state = orca_sync._state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": olive})
    if field == "installed":
        del state["installed"]                      # read only of a Hub with no record per slicer
    else:
        state["installed_trees"] = {"base": None, "orca": None}
    *outer, key = field.split(".")
    (state[outer[0]] if outer else state)[key] = value
    c = orca_sync.OrcaClient(state, orca_sync._zip(STAMP, live, olive))
    outcome = orca_sync._run(c, folders, orca, dirs, role=role)
    owners_only = field in ("owner", "you") and role == "auto"
    if field in ("build", "build.stamp"):
        assert outcome == "no_build"
        assert "names a build in a form PC Sync cannot read" in _log(dirs)
    elif field == "build.live_hash" and role == "auto":
        assert outcome == "rebuild_requested"       # as of a build that names no hash
    elif owners_only:
        assert outcome == "other_pc"
        device = "that PC Sync cannot read" if field == "owner" else "dev1"
        assert f"sync PC is device {device})" in _log(dirs)
    else:
        assert outcome == "installed"
        assert sync_io.load_state(dirs)["installed"]["trees"] == ["base", "orca"]


@pytest.mark.parametrize("body", [b"[" * 200_000, b'{"a":' * 200_000], ids=["list", "table"])
def test_an_answer_nested_too_deep_is_one_of_a_wrong_shape(body):
    assert _refusal(502, body).message == client.STATUS_WORDS[502]
    with pytest.raises(client.ApiError) as caught:
        client.Client._result(200, body, False)
    assert caught.value.code == "bad_response" and "Recursion" not in str(caught.value)


@pytest.mark.parametrize("at", ["/api/info", "/api/sync/state"])
def test_pairing_with_an_answer_nested_too_deep_shows_no_traceback(srv, paths, at, capsys):  # noqa: F811
    srv.httpd.respond = lambda m, p, b: ((200, "application/json", b"[" * 200_000) if p.startswith(at)
                                         else _respond(m, p, b))
    assert _main(paths, "pair", stdin=_link(srv) + "\n") == 1
    out = capsys.readouterr()
    assert "not in a form PC Sync can read" in out.out + out.err
    assert "Recursion" not in out.out + out.err and "Traceback" not in out.out + out.err


def _cert_error():
    error = ssl.SSLError(1, "raw words")
    error.reason = "CERTIFICATE_UNKNOWN"
    return error


@pytest.mark.parametrize("connected,raised,words", [
    (False, ConnectionRefusedError(111, "raw words"), client.NOT_REACHED),
    (False, TimeoutError("raw words"), client.NOT_REACHED),
    (False, ssl.SSLEOFError(8, "raw words"), client.NOT_REACHED),
    (False, ssl.SSLError(1, "raw words"), client.NOT_A_HUB),
    (False, _cert_error(), client.BAD_CERT),
    (True, http.client.RemoteDisconnected("raw words"), client.CUT_OFF),
    (True, ConnectionResetError(104, "raw words"), client.CUT_OFF),
    (True, http.client.IncompleteRead(b"raw words"), client.CUT_OFF),
    (True, TimeoutError("raw words"), client.CUT_OFF),
    (True, http.client.BadStatusLine("HTTP/1.1 abc raw words"), client.NOT_A_HUB),
    (True, http.client.LineTooLong("raw words"), client.NOT_A_HUB),
    (True, http.client.HTTPException("raw words"), client.NOT_A_HUB),
    (True, http.client.UnknownProtocol("raw words"), client.NOT_A_HUB),
], ids=lambda v: type(v).__name__ if isinstance(v, Exception) else None)
def test_a_broken_connection_is_told_by_kind(monkeypatch, connected, raised, words):
    def fail(*a, **k):
        raise raised
    monkeypatch.setattr(client._PinnedConnection, "connect", (lambda self: None) if connected else fail)
    monkeypatch.setattr(client._PinnedConnection, "request", lambda *a, **k: None)
    monkeypatch.setattr(client._PinnedConnection, "getresponse", fail)
    with pytest.raises(client.Offline) as caught:
        client.Client({"host": "h", "fp": "a" * 64}, None).state()
    assert str(caught.value) == (f"h:8710: {words}" if connected else f"could not reach the Hub (h: {words})")


def test_a_hub_that_cannot_be_asked_for_its_certificate_is_told_the_same_way(monkeypatch):
    def refuse(*a, **k):
        raise ConnectionRefusedError(111, "raw words")
    monkeypatch.setattr(client.socket, "create_connection", refuse)
    with pytest.raises(client.Offline) as caught:
        client.fetch_peer("h", 1)
    assert str(caught.value) == f"could not reach h:1 ({client.NOT_REACHED})"


@pytest.mark.parametrize("at", ["noted", "old moved", "end"])
@pytest.mark.parametrize("damage", [
    {"dest": "Foreign-1", "old_key": GONE}, {"dest": "Foreign-1", "old_key": ""},
    {"dest": "Foreign-1", "old_key": "Foreign-1"},
], ids=repr)
def test_the_states_own_folder_settles_which_name_is_right(tmp_path, damage, at):
    test_a_damaged_note_is_finished_and_backups_stay_under_their_folder(tmp_path, damage, at)


def test_a_name_only_one_field_has_is_not_used(tmp_path):
    folders, dirs, c = _setup(tmp_path)
    before = sorted(row for rows in _kept(dirs).values() for row in rows)
    own = [name for name, _ in _kept(dirs)["backups"]]     # the old first folder's backups
    st = sync_io.load_state(dirs)
    del st["folder"]                                # the old folder is unknown
    sync_io.save_state(dirs, st)
    _stopped_change(dirs, None, folders["new"], T0 + HOUR, "noted")
    st = sync_io.load_state(dirs)
    st["moving"]["dest"] = "Foreign-1"
    sync_io.save_state(dirs, st)
    _change(folders, dirs, c)
    assert not (dirs.base / "folders" / "Foreign-1").exists()
    kept = _kept(dirs)
    assert list(kept) == ["backups"] and sorted(c for _, c in kept["backups"]) == sorted(c for _, c in before)  # renamed
    line = next(x for x in _log(dirs).splitlines() if "does not say for certain" in x)
    assert own and all(name in line for name in own) and str(dirs.backups) in line


def test_the_names_the_hub_sent_are_cleaned_where_they_are_printed(two):  # noqa: F811
    stable, _, dirs = two
    said = []                                       # the lines the run logs
    sec = _sec(dirs)
    sec.ensure()
    name = "Acme\x1b\r\nFAKE\u200b"
    rec = {"owed_accept": [name], "owed_build": {name: "20261101-000000"}}
    sync.Run._drop_earlier_owed(types.SimpleNamespace(log=said.append), stable, sec, rec, STAMP)
    assert len(said) == 1 and "\x1b" not in said[0] and "\r" not in said[0] and "\u200b" not in said[0]
    assert "\\x1b" in said[0]

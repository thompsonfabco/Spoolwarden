"""The texts of a run about a Hub's answer are plain (no Python class, dictionary, hash or page of HTML, no control
characters), an answer of a wrong shape is one line, a build copy that cannot be removed is not written later, and a
damaged note of a change of folder ends no run with an error."""
import json

import pytest

from sw_sync import client, installer, store, sync, sync_io, zips
from test_both_studios import NEW, STAMP, T0, _build, _live, _log, _run, _sec, _state, _zip, Client2, two  # noqa: F401
from test_orca_sync import OrcaClient, env  # noqa: F401
from test_orca_sync import _run as _orca_run, _state as _orca_state
from test_pcsync_move import _change, _in_use, _setup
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


@pytest.mark.parametrize("role", ["auto", "secondary"])
@pytest.mark.parametrize("wrong", [
    {"owner": {"id": 1}}, {"you": ["dev1"]}, {"build": "text"}, {"build": {"stamp": 5}},
    {"build": {"stamp": "s\nFAKE"}}, {"build": {"stamp": STAMP, "live_hash": []}},
    {"build": {"stamp": STAMP, "orca_live_hash": {}}}, {"installed": "x"}, {"installed_trees": "x"},
    {"installed_trees": {"base": "x"}},
])
def test_a_state_of_a_wrong_shape_is_one_plain_refusal(two, wrong, role):  # noqa: F811
    stable, beta, dirs = two
    c = Client2({**_state(stable, build=_build(STAMP, stable)), **wrong}, _zip(live_hash=_live(stable)))
    with pytest.raises(client.ApiError) as caught:
        _run(c, stable, dirs, [beta], role=role)
    assert str(caught.value) == "server said 200 bad_response: the Hub's state is not in a form PC Sync can read"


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


@pytest.mark.parametrize("error", [OSError, zips.TooLarge])
@pytest.mark.parametrize("step", ["_tree_hash", "orca_system"])
def test_an_orca_folder_that_fails_is_named_without_the_long_path_prefix(env, monkeypatch, step, error):  # noqa: F811
    folders, orca, dirs = env
    long = "\\\\?\\C:\\orca\\a.json"
    st = _orca_state(folders, orca)  # before anything fails

    def fail(*a, **k):
        raise error(long)
    if step == "orca_system":
        monkeypatch.setattr(zips, "orca_system", fail)
    else:
        real = sync.Run._tree_hash
        monkeypatch.setattr(sync.Run, "_tree_hash",
                            lambda self, p: fail() if p == orca.user_filament else real(self, p))
    st.update(orca_live_hash=None, orca_system_hash=None)
    _orca_run(OrcaClient(st), folders, orca, dirs)
    kept = [row["error"] for row in sync_io.load_state(dirs)["rejected"].values()]
    assert kept == ["C:\\orca\\a.json"]
    assert "\\\\?\\" not in _log(dirs)


def test_a_change_of_folder_waits_for_a_build_copy_that_cannot_be_removed(tmp_path):
    folders, dirs, c = _setup(tmp_path)
    held = sync_io.held_dir(_sec(dirs, STABLE_KEY))
    held.mkdir(parents=True)
    (held / "left.json").write_text("{}", encoding="utf-8")
    with _in_use(held, held / "left.json"):
        with pytest.raises(PermissionError) as caught:
            _change(folders, dirs, c)
    assert "left.json" in str(caught.value) or "differing" in str(caught.value)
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
    with _in_use(held, held / "left.json"):
        assert _run(c, stable, dirs, [beta]) == "installed"
    rec = sync_io.load_state(sec)
    assert rec["installed"]["stamp"] == STAMP and rec["differing"] == []
    assert "copies for apply-updates could not be replaced: " in _log(dirs)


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
    _change(folders, dirs, c)
    assert "moving" not in sync_io.load_state(dirs)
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

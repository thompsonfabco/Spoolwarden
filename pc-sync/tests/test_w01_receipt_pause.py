"""A primary must settle its installation receipt before sending later live data."""

import pytest

from sw_sync import __main__ as cli, client, store, studio, sync_io
from test_orca_sync import OrcaClient, _all, _matching, _run, _state, _uploads, _zip, env  # noqa: F401
from test_sync import STAMP, T0


def _primary(folders, orca):
    live, olive = _matching(folders, orca)
    build = {"stamp": STAMP, "live_hash": live, "orca_live_hash": olive}
    state = _state(folders, orca, build=build)
    state["accepted_updates"] = _all(STAMP)
    return OrcaClient(state, _zip(live_hash=live, orca_live_hash=olive))


@pytest.mark.parametrize("bambu", [None, {"stamp": "20261001-010203", "at": 1}, {"stamp": STAMP, "at": 1}])
def test_orca_only_primary_recognizes_its_receipt_next_run(env, bambu):
    folders, orca, dirs = env
    c = _primary(folders, orca)
    c.st["installed"] = bambu
    assert _run(c, None, orca, dirs, role="primary") == "installed"
    assert c.trees == [["orca"]] and _uploads(c) == ["orca_live"]
    assert "report" not in sync_io.load_state(dirs)

    c.st.update(installed=bambu, orca_stamp=STAMP)
    c.calls.clear()
    assert _run(c, None, orca, dirs, now=T0 + 600, role="primary") == "up_to_date"
    assert not [call for call in c.calls if call[0] in ("build", "installed", "upload")]


def test_rejected_receipt_pauses_even_after_restart_and_adding_bambu(env):
    folders, orca, dirs = env
    c = _primary(folders, orca)
    c.fail["installed"] = client.ApiError(400, "bad_request", "invalid trees")
    with pytest.raises(client.ApiError) as exc:
        _run(c, None, orca, dirs, role="primary")
    assert exc.value.status == 400 and not _uploads(c)
    saved = sync_io.load_state(dirs)
    assert saved["report"] == STAMP and saved["report_trees"] == ["orca"]
    assert saved["report_written"] == c.written[0] and saved["orca_live_owed"]

    # A fresh client would now accept the old receipt and needs both live trees.
    restarted = OrcaClient(dict(c.st, live_hash=None, orca_live_hash=None))
    assert _run(restarted, folders, orca, dirs, now=T0 + 86400, role="primary") == "report_rejected"
    assert not [call for call in restarted.calls if call[0] in ("installed", "upload", "build")]
    after = sync_io.load_state(dirs)
    for key in ("report", "report_trees", "report_written", "orca_live_owed", "installed"):
        assert after[key] == saved[key]


def test_transient_error_still_retries_before_later_uploads(env):
    folders, orca, dirs = env
    c = _primary(folders, orca)
    c.fail["installed"] = client.ApiError(503, "unavailable", "try later")
    with pytest.raises(client.ApiError):
        _run(c, folders, orca, dirs, role="primary")
    assert not _uploads(c)
    c.fail.clear()
    c.calls.clear()
    _run(c, folders, orca, dirs, now=T0 + 600, role="primary")
    assert [x[0] for x in c.calls if x[0] in ("installed", "upload")] == ["installed", "upload", "upload"]
    assert c.trees == [["base", "orca"]] * 2 and c.written[0] == c.written[1]
    assert "report" not in sync_io.load_state(dirs)


@pytest.fixture
def rejected(env, monkeypatch):
    folders, orca, dirs = env
    c = _primary(folders, orca)
    c.fail["installed"] = client.ApiError(400, "bad_request", "invalid trees")
    with pytest.raises(client.ApiError) as exc:
        _run(c, folders, orca, dirs, role="primary")
    assert exc.value.status == 400 and c.trees == [["base", "orca"]]
    c.fail.clear()
    c.calls.clear()
    _configure_primary(dirs, orca, c, monkeypatch)
    return folders, orca, dirs, c


def _configure_primary(dirs, orca, c, monkeypatch):
    store.save_config(dirs, {"host": "hub.invalid", "port": 443, "fp": "0" * 64, "role": "primary"})
    store.save_token(dirs, "fixture-only-device-token")
    monkeypatch.setattr(cli, "_sync_client", lambda *a, **kw: c)
    monkeypatch.setattr(cli, "_locate_orca", lambda *a, **kw: orca)
    monkeypatch.setattr(cli, "_task_registered", lambda: None)
    monkeypatch.setattr(studio, "running", lambda: False)
    monkeypatch.setattr(studio, "orca_running", lambda: False)


def _command(tmp_path, action):
    return cli.main(["--appdata", str(tmp_path / "appdata"), "--localappdata", str(tmp_path / "local"), action])


def test_rejection_heartbeat_on_first_failure_and_hourly_while_paused(env, monkeypatch, tmp_path):
    folders, orca, dirs = env
    c = _primary(folders, orca)
    _configure_primary(dirs, orca, c, monkeypatch)
    c.fail["installed"] = client.ApiError(400, "bad_request", "invalid trees")
    assert _command(tmp_path, "run") == 1
    assert [x for x in c.calls if x[0] == "installed"] == [("installed", STAMP)]
    assert not _uploads(c)
    assert c.calls.count(("heartbeat", "error_server")) == 1

    c.fail.clear()
    c.calls.clear()
    assert _command(tmp_path, "run") == 1
    assert not c.calls
    state = sync_io.load_state(dirs)
    assert state["report_rejected"] and state["report"] == STAMP
    state["heartbeat"]["at"] -= 3601
    sync_io.save_state(dirs, state)
    assert _command(tmp_path, "run") == 1
    assert c.calls == [("heartbeat", "error_server")]
    after = sync_io.load_state(dirs)
    for key in ("report_rejected", "report", "report_written", "report_trees", "live_owed", "orca_live_owed"):
        assert after[key] == state[key]


def test_status_explains_rejection_and_run_exits_one(rejected, tmp_path, capsys):
    _, _, dirs, c = rejected
    assert _command(tmp_path, "status") == 0
    output = capsys.readouterr().out.lower()
    for part in (STAMP, "bambu", "orca", "invalid trees", "paused", "retry-report", "dismiss-report"):
        assert part in output
    assert _command(tmp_path, "run") == 1
    assert sync_io.load_state(dirs)["report"] == STAMP
    assert not [x for x in c.calls if x[0] in ("installed", "upload", "build")]


@pytest.mark.parametrize("status, code", [(400, "bad_request"), (404, "not_found"), (503, "unavailable")])
def test_retry_once_preserves_hold_until_accepted(rejected, tmp_path, status, code):
    folders, orca, dirs, c = rejected
    c.fail["installed"] = client.ApiError(status, code, "still rejected")
    assert _command(tmp_path, "retry-report") == 1
    c.fail.clear()
    assert _run(c, folders, orca, dirs, role="primary") == "report_rejected"
    assert [x for x in c.calls if x[0] == "installed"] == [("installed", STAMP)]
    assert not _uploads(c)
    assert _command(tmp_path, "retry-report") == 0
    assert [x for x in c.calls if x[0] == "installed"] == [("installed", STAMP)] * 2
    assert c.trees == [["base", "orca"]] * 3 and c.written == [c.written[0]] * 3
    assert "report" not in sync_io.load_state(dirs)
    _run(c, folders, orca, dirs, now=T0 + 600, role="primary")
    assert _uploads(c) == ["live", "orca_live"]


def test_dismiss_requires_confirmation_and_preserves_owed_uploads(rejected, tmp_path, monkeypatch):
    folders, orca, dirs, c = rejected
    before = sync_io.load_state(dirs)
    monkeypatch.setattr(cli, "_ask", lambda prompt: "n")
    _command(tmp_path, "dismiss-report")
    assert sync_io.load_state(dirs)["report"] == STAMP
    assert _run(c, folders, orca, dirs, role="primary") == "report_rejected"
    monkeypatch.setattr(cli, "_ask", lambda prompt: "yes")
    assert _command(tmp_path, "dismiss-report") == 0
    after = sync_io.load_state(dirs)
    assert not {"report", "report_trees", "report_written"}.intersection(after)
    for key in ("installed", "live_owed", "orca_live_owed"):
        assert after[key] == before[key]
    c.st["build"] = None
    _run(c, folders, orca, dirs, now=T0 + 600, role="primary")
    assert _uploads(c) == ["live", "orca_live"]
    assert not [x for x in c.calls if x[0] == "installed"]


def test_repairing_does_not_repost_or_release_the_hold(rejected, monkeypatch, tmp_path):
    _, _, dirs, c = rejected
    saved = sync_io.load_state(dirs)
    monkeypatch.setattr(client, "Client", lambda *a, **kw: c)
    monkeypatch.setattr(c, "info", lambda: {"name": "Test Hub"}, raising=False)
    with store.single_instance(dirs):
        assert cli._finish_pair(dirs, store.load_config(dirs), "replacement-fixture-token") == 0
    assert _command(tmp_path, "run") == 1
    assert not [x for x in c.calls if x[0] in ("installed", "upload", "build")]
    after = sync_io.load_state(dirs)
    for key in ("report", "report_trees", "report_written", "report_rejected", "live_owed", "orca_live_owed"):
        assert after[key] == saved[key]


def test_secondary_can_check_for_build_without_releasing_primary_hold(rejected):
    folders, orca, dirs, c = rejected
    c.st["build"] = None
    assert _run(c, folders, orca, dirs, role="secondary") == "no_build"
    assert ("state",) in c.calls
    c.st.update(build={"stamp": "20261201-010203"}, live_hash=None, system_hash=None,
                orca_live_hash=None, orca_system_hash=None)
    assert _run(c, folders, orca, dirs, role="primary") == "report_rejected"
    assert not [x for x in c.calls if x[0] in ("installed", "upload", "build")]
    assert sync_io.load_state(dirs)["report"] == STAMP

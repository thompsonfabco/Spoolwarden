"""D64: an install report the Hub refuses pauses the uploads of its slicer until the Hub takes it or the user dismisses
it. Newer builds and the other slicer go on, and a Hub that is busy is not a refusal."""
from types import SimpleNamespace

import pytest
from test_orca_sync import N, OINFO, OPRESET, _run, _zip
from test_orca_sync import env  # noqa: F401  (env is a fixture)
from test_sync import STAMP, T0
from test_sync_receipts import NEXT, Hub, _change, _names, _new_presets, _offer, _read, _refused_install

from sw_sync import __main__ as cli
from sw_sync import client, config_gui, store, sync, sync_io, treehash

DAY = 24 * 3600        # seconds in one day


def _row(stamp=STAMP, trees=("orca",), **more):
    return {"stamp": stamp, "trees": list(trees), "written": None, "install_id": "a" * 32, "error": "400 bad",
            "since": T0, "tried": T0, **more}


def _held(dirs):
    return sync_io.held_reports(sync_io.load_state(dirs))


def _uploaded(c):
    return [call[1] for call in c.calls if call[0] == "upload"]


def test_a_refused_report_pauses_the_uploads_of_its_slicer_and_says_so(env):  # noqa: F811
    c, orca, dirs = _refused_install(env)
    assert not _uploaded(c)
    _change(orca, N, nozzle_temperature=["233"])
    c.calls.clear()
    _run(c, None, orca, dirs, now=T0 + 60)
    assert not _uploaded(c)
    log = (dirs.base / "sync.log").read_text(encoding="utf-8")
    assert "uploads of your Orca Slicer presets are paused" in log
    assert "spoolwarden-sync retry-report" in log and "spoolwarden-sync dismiss-report" in log


def test_the_other_slicer_keeps_uploading(env):  # noqa: F811
    folders, orca, dirs = env
    sync_io.save_state(dirs, {"held_reports": [_row()]})       # as the version before this one saved it
    state, _ = _offer(folders, orca)
    state.update(build=None, live_hash=None, system_hash=None, orca_live_hash=None, orca_system_hash=None)
    c = Hub(state, refuse=("orca",))
    _run(c, folders, orca, dirs, now=T0 + 60)
    assert _uploaded(c) == ["live", "system"]


def test_a_newer_build_from_the_hubs_old_copy_goes_in_while_paused(env):  # noqa: F811
    c, orca, dirs = _refused_install(env)
    old = treehash.tree_hash(orca.user_filament)    # what the Hub holds: it gets nothing while paused
    _change(orca, N, nozzle_temperature=["233"])
    c.st["orca_live_hash"] = old
    c.st["build"] = {"stamp": NEXT, "orca_live_hash": old}
    c.zip = _zip(stamp=NEXT, orca_live_hash=old, base={}, orca=_new_presets())
    assert _run(c, None, orca, dirs, now=T0 + 600) == "installed"
    assert _read(orca, N)["nozzle_temperature"] == ["233"] and not _uploaded(c)
    assert [row["stamp"] for row in _held(dirs)] == [STAMP, NEXT]


def test_no_refused_report_is_dropped_by_number_or_age(env):  # noqa: F811
    folders, orca, dirs = env
    r = sync.Run(Hub(_offer(folders, orca)[0], refuse=("base",)), folders, dirs, lambda: False, None, T0, None, orca)
    stamps = [f"20261102-0100{n:02d}" for n in range(12)]
    for stamp in stamps:
        r.report(stamp, ["base"], {"base": []}, stamp)
    r.now = T0 + 400 * DAY
    r._retry_held()
    assert [row["stamp"] for row in _held(dirs)] == stamps


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_a_busy_hub_is_no_refusal_and_the_run_goes_on(env, status):  # noqa: F811
    folders, orca, dirs = env
    sync_io.save_state(dirs, {"held_reports": [_row()]})
    state, _ = _offer(folders, orca)
    state.update(build=None, live_hash=None)
    c = Hub(state)
    c.fail["installed"] = client.ApiError(status, "busy", "later")
    _run(c, folders, orca, dirs, now=T0 + 2 * DAY)
    assert "live" in _uploaded(c) and _held(dirs) == [_row()]


def test_a_hub_that_is_busy_for_a_new_report_pauses_nothing(env):  # noqa: F811
    folders, orca, dirs = env
    c = Hub(*_offer(folders, orca))
    c.fail["installed"] = client.ApiError(503, "busy", "later")
    with pytest.raises(client.ApiError):
        _run(c, folders, orca, dirs)
    assert not _held(dirs) and not sync_io.paused_trees(sync_io.load_state(dirs))


def _one_run(monkeypatch, c, orca, now):
    """`retry-report` runs one sync; here it is one against the test's Hub."""
    monkeypatch.setattr(cli, "cmd_run", lambda dirs, *_a, **_kw: _run(c, None, orca, dirs, now=now) and 0)


def test_retry_report_sends_at_once_and_the_uploads_go_on(env, monkeypatch, capsys):  # noqa: F811
    c, orca, dirs = _refused_install(env)
    _one_run(monkeypatch, c, orca, T0)          # no wait between two tries has passed
    c.calls.clear()
    assert cli.cmd_retry_report(dirs, None) == 1
    assert _names(c, "refused") and "refused the install report again" in capsys.readouterr().out
    c.refuse = ()
    c.calls.clear()
    assert cli.cmd_retry_report(dirs, None) == 0
    assert not _held(dirs) and "orca_live" in _uploaded(c)


def test_dismiss_report_asks_first_and_then_uploads_again(env, monkeypatch):  # noqa: F811
    c, orca, dirs = _refused_install(env)
    monkeypatch.setattr(cli, "_ask", lambda _prompt: "n")
    assert cli.cmd_dismiss_report(dirs) == 1 and _held(dirs)
    assert cli.main(["--localappdata", str(dirs.base.parent), "dismiss-report", "-y"]) == 0
    assert not _held(dirs) and sync_io.unknown_stamps(sync_io.load_state(dirs)) == {"orca": STAMP}
    c.calls.clear()
    _run(c, None, orca, dirs, now=T0 + 60)
    assert "orca_live" in _uploaded(c) and not _names(c, "refused") and not _names(c, "build")


def test_dismiss_leaves_a_report_that_was_not_shown(env):  # noqa: F811
    _, _, dirs = env
    sync_io.save_state(dirs, {"held_reports": [_row(), _row(NEXT, ("base",))]})
    assert cli.cmd_dismiss_report(dirs, yes=True, shown=[_row()]) == 0
    assert _held(dirs) == [_row(NEXT, ("base",))]


def test_status_says_what_is_paused_why_and_the_ways_out(env, tmp_path, capsys):  # noqa: F811
    _, _, dirs = env
    store.save_config(dirs, {"host": "hub.local", "port": 8710, "fp": "0" * 64, "device": "dev1"})
    sync_io.save_state(dirs, {"held_reports": [_row()]})
    cli.cmd_status(dirs, tmp_path / "appdata")
    out = capsys.readouterr().out
    for words in ("Uploads paused:", "Orca Slicer", STAMP, "400 bad", "retry-report", "dismiss-report"):
        assert words in out


def test_the_settings_window_shows_the_pause_and_dismisses_what_it_showed(env):  # noqa: F811
    _, _, dirs = env
    store.save_config(dirs, {"host": "hub.local", "port": 8710, "fp": "0" * 64, "device": "dev1"})
    sync_io.save_state(dirs, {"held_reports": [_row()]})
    said, shown, button = [], [], SimpleNamespace(configure=lambda **_kw: None)
    var = SimpleNamespace(set=lambda _value: None)
    window = SimpleNamespace(
        controller=SimpleNamespace(dirs=dirs), busy=False, root=None, banner_info=None, pair_btn=button, auth_btn=button,
        hub_var=var, auth_var=var, sync_var=var, report_label=SimpleNamespace(configure=lambda text: said.append(text)),
        report_row=SimpleNamespace(pack=lambda **_kw: shown.append(True), pack_forget=lambda: shown.append(False)),
        messagebox=SimpleNamespace(askyesno=lambda *_a, **_kw: True), _on_report_done=said.append,
    )
    config_gui.ConfigWindow.refresh_status_banner(window, check_task=False)
    assert shown == [True] and said[0].startswith("Uploads of your Orca Slicer presets are paused")
    config_gui.ConfigWindow.on_dismiss_report(window)
    assert not _held(dirs) and said[-1] == "Install report dismissed."
    config_gui.ConfigWindow.refresh_status_banner(window, check_task=False)
    assert shown == [True, False]

"""D64: an install report the Hub refuses pauses the uploads of its slicer until the Hub takes it or the user dismisses
it. Newer builds and the other slicer go on, and a Hub that is busy is not a refusal."""
import json
from types import SimpleNamespace

import pytest
from test_orca_sync import N, OINFO, OPRESET, _run, _zip
from test_orca_sync import env  # noqa: F401  (env is a fixture)
from test_sync import PRESET, STAMP, T0
from test_sync_receipts import NEXT, Hub, _change, _names, _new_presets, _offer, _read, _refused_install

from sw_sync import __main__ as cli
from sw_sync import client, config_gui, installer, store, sync, sync_io, treehash

DAY = 24 * 3600        # seconds in one day
B = "Acme PETG @BBL H2D"  # a Bambu Studio preset that only the Hub's build brings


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
    st = sync_io.load_state(dirs)               # refused 10 days ago, last sent an hour ago: not due by itself
    sync_io.save_state(dirs, {**st, "held_reports": [{**st["held_reports"][0], "since": T0 - 10 * DAY, "tried": T0 - 3600}]})
    _one_run(monkeypatch, c, orca, T0)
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


def test_an_accepted_report_takes_its_slicer_out_of_an_older_refused_one(env):  # noqa: F811
    folders, orca, dirs = env
    state, _ = _offer(folders, orca)
    state.update(build=None, live_hash=None, system_hash=None, orca_live_hash=None, orca_system_hash=None)
    c = Hub(state, refuse=("orca",))
    r = sync.Run(c, folders, dirs, lambda: False, None, T0, None, orca)
    r.report(STAMP, ["base", "orca"], {"base": [], "orca": []}, "a" * 32)
    r.report(NEXT, ["base"], {"base": []}, "b" * 32)    # Orca Slicer is gone or switched off since
    assert [(row["stamp"], row["trees"]) for row in _held(dirs)] == [(STAMP, ["orca"])]
    _run(c, folders, orca, dirs, now=T0 + 60)
    assert _uploaded(c) == ["live", "system"]


def _installed_both(env, held):
    """Build STAMP is in both slicers and `held` are the refused reports; the Hub."""
    folders, orca, dirs = env
    c = Hub(*_offer(folders, orca, base={B: dict(PRESET, name=B)}, orca_tree=_new_presets()))
    assert _run(c, folders, orca, dirs) == "installed"
    st = sync_io.load_state(dirs)
    sync_io.save_state(dirs, {**st, "held_reports": held})
    return c


def _rebuild_words(env, held, edit_bambu=False, edit_orca=False):
    """The status words of the run that finds edits made since build STAMP went into both slicers."""
    folders, orca, dirs = env
    c = _installed_both(env, held)
    for on, slicer, name in ((edit_bambu, folders, f"base/{B}"), (edit_orca, orca, N)):
        if on:
            _change(slicer, name, nozzle_temperature=["233"])
    c.fail["installed"] = client.ApiError(503, "busy", "later")    # the held report stays held
    assert _run(c, folders, orca, dirs, now=T0 + 60) == "rebuild_requested"
    return sync_io.load_state(dirs)["last"]["detail"]


def test_edits_in_a_paused_slicer_are_not_said_to_be_sent(env):  # noqa: F811
    words = _rebuild_words(env, [_row()], edit_orca=True)
    assert "your Orca Slicer changes since then stay on this PC while uploads are paused" in words
    assert "were sent" not in words


def test_edits_in_both_slicers_with_one_paused_say_which_were_sent(env):  # noqa: F811
    words = _rebuild_words(env, [_row()], edit_bambu=True, edit_orca=True)
    assert "your Bambu Studio changes since then were sent" in words
    assert "your Orca Slicer changes since then stay on this PC" in words


def test_edits_in_the_slicer_that_is_not_paused_are_said_to_be_sent(env):  # noqa: F811
    words = _rebuild_words(env, [_row()], edit_bambu=True)
    assert "your Bambu Studio changes since then were sent" in words and "Orca" not in words


def test_a_build_without_the_paused_slicers_presets_is_not_said_to_have_them_sent(env):  # noqa: F811
    folders, orca, dirs = env
    state, _ = _offer(folders, orca)
    r = sync.Run(Hub(state), folders, dirs, lambda: False, None, T0, None, orca)
    r.server, r.orca_on, r.st["held_reports"] = state, True, [_row()]
    assert r._orca_catch_up(STAMP, {"orca_live_hash": None}, state["live_hash"], state) == "rebuild_requested"
    words = r.st["last"]["detail"]
    assert "they stay on this PC while uploads are paused" in words and "were sent" not in words


def _uploaded_run_words(env, c, now):
    """The status words of a run that uploads and finds build STAMP installed."""
    folders, orca, dirs = env
    c.calls.clear()
    assert _run(c, folders, orca, dirs, now=now) == "uploaded"
    return sync_io.load_state(dirs)["last"]["detail"]


PAUSED_ORCA_WORDS = ("the server has your latest Bambu Studio presets; "  # what a run says while Orca Slicer is paused
                     "your Orca Slicer changes since then stay on this PC while uploads are paused")


def test_a_preset_saved_in_both_slicers_is_not_said_to_be_on_the_server_from_the_paused_one(env):  # noqa: F811
    folders, orca, _ = env
    c = _installed_both(env, [_row()])
    c.fail["installed"] = client.ApiError(503, "busy", "later")    # the held report stays held
    for path, preset in ((folders.user_filament / "base", PRESET), (orca.user_filament, OPRESET)):
        (path / "My own PLA.json").write_text(json.dumps(dict(preset, name="My own PLA")), encoding="utf-8")
    words = _uploaded_run_words(env, c, T0 + 60)
    assert _uploaded(c) == ["live"]
    assert PAUSED_ORCA_WORDS in words


def test_an_edit_already_asked_for_in_the_paused_slicer_is_not_said_to_be_on_the_server(env):  # noqa: F811
    folders, orca, dirs = env
    c = _installed_both(env, [_row()])
    c.fail["installed"] = client.ApiError(503, "busy", "later")    # the held report stays held
    _change(orca, N, nozzle_temperature=["233"])
    assert _run(c, folders, orca, dirs, now=T0 + 60) == "rebuild_requested"
    (folders.system_filament / "New system PLA.json").write_text(json.dumps(PRESET), encoding="utf-8")
    words = _uploaded_run_words(env, c, T0 + 120 + sync.REQUEST_RETRY)
    assert _uploaded(c) == ["system"]
    assert PAUSED_ORCA_WORDS in words


def _refused_by_older_hub(env):  # noqa: F811
    """As _refused_install, by a Hub like 0.8.2: its state has no install record per slicer."""
    folders, orca, dirs = env
    (orca.user_filament / f"{N}.json").unlink()
    state, data = _offer(folders, orca, base={}, orca_tree=_new_presets())
    c = Hub(state, data, refuse=("orca",))
    del c.st["installed_trees"]
    assert _run(c, None, orca, dirs) == "installed"
    _change(orca, N, nozzle_temperature=["233"])
    c.calls.clear()
    return c, orca, dirs


def test_a_report_an_older_hub_refuses_pauses_nothing(env, tmp_path, capsys):  # noqa: F811
    c, orca, dirs = _refused_by_older_hub(env)
    _run(c, None, orca, dirs, now=T0 + 60)
    assert "orca_live" in _uploaded(c)
    assert [row["old_hub"] for row in _held(dirs)] == [True]
    assert not sync_io.paused_trees(sync_io.load_state(dirs))
    log = (dirs.base / "sync.log").read_text(encoding="utf-8")
    assert "older than this Slicer Sync" in log and "are paused" not in log
    store.save_config(dirs, {"host": "hub.local", "port": 8710, "fp": "0" * 64, "device": "dev1"})
    cli.cmd_status(dirs, tmp_path / "appdata")
    out = capsys.readouterr().out
    assert "Uploads paused:" not in out
    for words in ("Install report:", "after its update", STAMP, "dismiss-report"):
        assert words in out


def test_the_updated_hub_that_still_refuses_pauses(env):  # noqa: F811
    c, orca, dirs = _refused_by_older_hub(env)
    _run(c, None, orca, dirs, now=T0 + 30)
    assert "orca_live" in _uploaded(c)
    c.st["installed_trees"] = {"base": None, "orca": None}       # the Hub was updated
    _change(orca, N, nozzle_temperature=["234"])
    c.calls.clear()
    _run(c, None, orca, dirs, now=T0 + 60)
    assert _names(c, "refused") and not _uploaded(c)
    assert [row["old_hub"] for row in _held(dirs)] == [False]
    assert sync_io.paused_trees(sync_io.load_state(dirs)) == {"orca"}


@pytest.mark.parametrize("both", [False, True])
def test_an_install_resumed_on_an_older_hub_pauses_nothing(env, monkeypatch, both):  # noqa: F811
    folders, orca, dirs = env
    c = Hub(*_offer(folders, orca, base={}, orca_tree=_new_presets()), refuse=("orca", "base"))
    del c.st["installed_trees"]
    f = folders if both else None

    def stop(*_a, **_kw):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(installer, "_replace_installed", stop)
        with pytest.raises(KeyboardInterrupt):
            _run(c, f, orca, dirs)
    _run(c, f, orca, dirs, now=T0 + 60)
    assert _held(dirs) and all(row["old_hub"] for row in _held(dirs))
    assert not sync_io.paused_trees(sync_io.load_state(dirs))


@pytest.mark.parametrize("old_hub, goes", [(True, "Uploads go on."), (False, "Uploads stay paused.")])
def test_the_words_for_a_refused_report_of_an_older_hub(env, tmp_path, monkeypatch, capsys, old_hub, goes):  # noqa: F811
    _, _, dirs = env
    store.save_config(dirs, {"host": "hub.local", "port": 8710, "fp": "0" * 64, "device": "dev1"})
    sync_io.save_state(dirs, {"held_reports": [_row(old_hub=old_hub)]})

    cli.cmd_status(dirs, tmp_path / "appdata")
    out = capsys.readouterr().out
    assert ("Uploads paused:" in out) is not old_hub and ("after its update" in out) is old_hub

    monkeypatch.setattr(cli, "cmd_run", lambda *_a, **_kw: 0)        # the run does not get to the report
    assert cli.cmd_retry_report(dirs, None) == 1
    assert f"was not sent this time; the next run sends it. {goes}" in capsys.readouterr().out

    def refused(*_a, **_kw):
        sync_io.save_state(dirs, {"held_reports": [_row(old_hub=old_hub)]})
        return 0

    monkeypatch.setattr(cli, "cmd_run", refused)
    assert cli.cmd_retry_report(dirs, None) == 1
    said = "takes the install report after its update" if old_hub else "refused the install report again (400 bad)"
    out = capsys.readouterr().out
    assert said in out and goes in out

    monkeypatch.setattr(cli, "_ask", lambda _prompt: "n")
    assert cli.cmd_dismiss_report(dirs) == 1
    assert f"Not dismissed. {goes}" in capsys.readouterr().out

    done = []
    window = SimpleNamespace(
        busy=False, controller=SimpleNamespace(dirs=dirs, appdata=None, layout=None),
        root=SimpleNamespace(after=lambda _ms, call, *args: call(*args)),
        set_busy=lambda *_a: None, _on_report_done=done.append,
    )
    monkeypatch.setattr(config_gui, "_cli", lambda: SimpleNamespace(cmd_retry_report=lambda *_a, **_kw: 1))
    monkeypatch.setattr(config_gui.threading, "Thread", lambda target, **_kw: SimpleNamespace(start=target))
    config_gui.ConfigWindow.on_retry_report(window)
    assert done == ["Not accepted yet. Uploads go on." if old_hub else "Not accepted. Uploads stay paused."]

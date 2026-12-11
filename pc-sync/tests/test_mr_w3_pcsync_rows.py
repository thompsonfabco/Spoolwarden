"""Wave 3 PC Sync rows: RTA-X0158, X0178, X0215, X0237, X0356."""
from __future__ import annotations

import inspect
import io
import json
import zipfile
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_cli import _dirs, _link, _main, paths, srv  # noqa: F401  (paths, srv are fixtures)
from test_sync import STAMP, FakeClient, _hashes, _synced_state, env  # noqa: F401  (env is a fixture)

from sw_sync import __main__ as cli
from sw_sync import client, installer, store, sync, sync_io


def _empty_build(live_hash):
    """A build zip with BUILD.json and no presets at all (what the Hub sends when it built none)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("BUILD.json", json.dumps({"stamp": STAMP, "live_hash": live_hash, "stale": []}))
    return buf.getvalue()


# ---------- RTA-X0158: a preset-less build is not reported as a success ----------

def test_empty_build_is_refused_with_its_own_code_and_exits_1(env):  # noqa: F811
    folders, dirs = env
    live = _hashes(folders)[0]
    c = FakeClient(_synced_state(folders, build={"stamp": STAMP, "live_hash": live, "created": 1,
                                                 "presets": 0, "problems": 0}), _empty_build(live))
    assert sync.run_once(c, folders, dirs, running=lambda: False, now=1_000_000.0) == "refused"
    last = sync_io.load_state(dirs)["last"]
    assert last["code"] == "empty_build"
    assert "no presets for the slicers on this PC" in last["detail"]
    assert cli._exit_code(dirs, "refused") == 1


def test_a_refusal_that_heals_itself_still_exits_0(env):  # noqa: F811
    _folders, dirs = env
    sync_io.save_state(dirs, {"last": {"outcome": "refused", "at": 1.0, "detail": "stale build"}})
    assert cli._exit_code(dirs, "refused") == 0
    assert cli._exit_code(dirs, "installed") == 0
    assert cli._exit_code(dirs, "other_pc") == 1


def test_installer_tags_the_empty_build(tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    (build / "BUILD.json").write_text(json.dumps({"stamp": STAMP}), encoding="utf-8")
    with pytest.raises(installer.Refused) as err:
        installer.install(build, None, store.data_dirs(tmp_path / "local"), running=lambda: False,
                          stamp_now="x", orca=None)
    assert err.value.code == "empty_build"


def test_status_does_not_call_a_refusal_a_success(paths, capsys):  # noqa: F811
    dirs = _dirs(paths)
    dirs.ensure()
    sync_io.save_state(dirs, {"last": {"outcome": "refused", "at": 1.0, "detail": "no presets"}})
    assert _main(paths, "status") == 0
    out = capsys.readouterr().out
    assert "Last run:        refused" in out
    assert "Last succeeded" not in out


# ---------- RTA-X0178: the hints name a command that runs as written ----------

def test_update_hints_name_presets_accept_updates(capsys):
    cli._differ_line("H2D", ["Acme PLA"])
    out = capsys.readouterr().out
    assert "sudo spoolwarden presets accept-updates" in out
    for mod in (cli, sync, sync_io):
        assert "profiles apply-updates" not in inspect.getsource(mod)


# ---------- RTA-X0215: pairing texts name the canonical pairing command ----------

def test_pairing_texts_name_pair_slicer_sync():
    from sw_sync import config_gui
    for mod in (cli, config_gui):
        src = inspect.getsource(mod)
        assert "'sudo spoolwarden pair'" not in src
        assert "pair --pc" not in src
    assert "'sudo spoolwarden pair --slicer-sync'" in inspect.getsource(cli)


# ---------- RTA-X0237: a slicer that never started gets told so ----------

def test_export_names_the_missing_prusaslicer_folder(tmp_path, monkeypatch, capsys):
    from sw_sync import prusa, sync_slicers

    live = tmp_path / "PrusaSlicer" / "filament"          # never created: PrusaSlicer has not been started
    dirs = store.AppDirs(tmp_path / "pc-sync")
    adapter = replace(prusa.ADAPTER, destination=lambda: live, running=lambda: False)
    monkeypatch.setattr(sync_slicers, "native_adapters", lambda: {"prusa": adapter})
    monkeypatch.setattr(store, "load_config", lambda d: {"host": "hub", "fp": "pin"})
    monkeypatch.setattr(store, "active_token", lambda d: "paired")
    payload = {"Spoolwarden 1 PLA.ini": b"filament_type = PLA\ntemperature = 210\n"}
    row = {"target": "prusa", "format": "ini", "files": 1, "version": 1, "schema_version": 1,
           "manifest_sha256": "0" * 64}
    hub = SimpleNamespace(export_state=lambda: {"stamp": "1", "exports": [row]},
                          export=lambda *args, **kwargs: payload)
    monkeypatch.setattr(cli.client, "Client", lambda *args: hub)
    assert cli.cmd_exports(dirs, "prusa", native=True, apply=True) == 1
    out = capsys.readouterr().out
    assert str(live) in out and "Start the slicer once" in out
    assert not live.exists()


# ---------- RTA-X0356: reconcile with the Hub down ends in a message, not a traceback ----------

@pytest.mark.parametrize("exc", [client.Offline("hub: down"), client.ApiError(503, "unavailable", "busy")])
def test_reconcile_offline_prints_a_message(tmp_path, monkeypatch, capsys, exc):
    from sw_sync import submit_queue

    def fail(*a, **k):
        raise exc

    dirs = store.AppDirs(tmp_path / "pc-sync")
    monkeypatch.setattr(cli, "_build_submit_client", lambda d: (None, object()))
    monkeypatch.setattr(submit_queue, "reconcile", fail)
    args = SimpleNamespace(queue_cmd="reconcile", queue_id=None)
    assert cli.cmd_submit_queue(dirs, args) == 1
    assert "Reconcile failed:" in capsys.readouterr().out


# ---------- RTA-X0156: a locked preset file gets a plain message, not a Python exception text ----------

def test_locked_preset_file_is_explained(srv, paths, monkeypatch, capsys):  # noqa: F811
    def locked(*a, **k):
        raise PermissionError(13, "Permission denied", "C:/Users/x/Acme PLA.json")

    assert _main(paths, "pair", stdin=_link(srv) + "\n") == 0
    monkeypatch.setattr(sync, "run_once", locked)
    assert _main(paths, "run") == 1
    out = capsys.readouterr().out
    assert "Acme PLA.json" in out and "another program has it open" in out
    assert "PermissionError" not in out


@pytest.mark.parametrize("err", [
    # Windows os.replace onto a preset another program holds: the hidden temp file first, the preset second
    PermissionError(13, "Access is denied", "C:/Users/x/.Acme PLA.json.fktmp", "C:/Users/x/Acme PLA.json"),
    # a temp name alone (opening the temp file failed) is shown as the preset it stands for
    PermissionError(13, "Access is denied", "C:/Users/x/.Acme PLA.json.fktmp"),
])
def test_locked_preset_is_named_not_the_temp_file(srv, paths, monkeypatch, capsys, err):  # noqa: F811
    def locked(*a, **k):
        raise err

    assert _main(paths, "pair", stdin=_link(srv) + "\n") == 0
    monkeypatch.setattr(sync, "run_once", locked)
    assert _main(paths, "run") == 1
    out = capsys.readouterr().out
    assert "Acme PLA.json" in out and "fktmp" not in out and ".Acme" not in out, out


# ---------- RTA-X0236: the stale-preset line says why ----------

def test_stale_line_says_why():
    assert "no longer builds them" in sync.STALE_WHY
    src = inspect.getsource(sync.Run)
    assert src.count("no longer generated{STALE_WHY}") == 2

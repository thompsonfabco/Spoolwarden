"""Native export staging and reconciliation preserve user-owned presets."""
import pytest
from sw_sync import store
from sw_sync.export_install import NativeAdapter, install, negotiate, stage, reconcile, restore_previous


def test_native_install_preserves_local_edits_and_deletions(tmp_path):
    live = tmp_path / "native"
    live.mkdir()
    state = tmp_path / "state"
    adapter = NativeAdapter("extra", "ini", 1, lambda: live, lambda: False, lambda name, data: None)
    (live / "Local.ini").write_bytes(b"local")
    files = {"New.ini": b"one", "Local.ini": b"new"}
    assert install(adapter, files, state) == {"Local.ini": "conflict", "New.ini": "create"}
    assert not (live / "New.ini").exists()
    install(adapter, files, state, apply=True)
    assert (live / "Local.ini").read_bytes() == b"local"
    assert install(adapter, {"New.ini": b"two"}, state, apply=True) == {"New.ini": "update"}
    (live / "New.ini").write_bytes(b"my edit")
    assert install(adapter, {"New.ini": b"three"}, state, apply=True) == {"New.ini": "conflict"}
    assert (live / "New.ini").read_bytes() == b"my edit"
    (live / "New.ini").unlink()
    assert install(adapter, {"New.ini": b"three"}, state, apply=True) == {"New.ini": "deleted_locally"}


def test_native_install_refuses_running_slicer(tmp_path):
    adapter = NativeAdapter("extra", "ini", 1, lambda: tmp_path, lambda: True, lambda *a: None)
    with pytest.raises(ValueError, match="close the slicer"):
        install(adapter, {"New.ini": b"one"}, tmp_path / "state", apply=True)


def test_cli_installs_only_reviewed_prusa_settings(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from sw_sync import __main__ as cli, prusa, sync_slicers

    live = tmp_path / "PrusaSlicer" / "filament"
    live.mkdir(parents=True)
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
    assert cli.cmd_exports(dirs, "prusa", native=True) == 0
    assert list(live.iterdir()) == []
    assert cli.cmd_exports(dirs, "prusa", native=True, apply=True) == 0
    installed = live / "Spoolwarden 1 PLA.ini"
    original = installed.read_bytes()
    payload[installed.name] += b"start_gcode = unreviewed\n"
    assert cli.cmd_exports(dirs, "prusa", native=True, apply=True) == 1
    assert installed.read_bytes() == original


@pytest.mark.parametrize("slicer", ["prusa", "superslicer"])
def test_the_first_layer_gets_the_temperatures_too(tmp_path, slicer):
    """The Hub's file (also an older Hub's) names no first layer, and the slicer then prints it at 200 with a cold bed."""
    from dataclasses import replace
    from sw_sync import prusa, superslicer

    live, state = tmp_path / "filament", tmp_path / "state"
    live.mkdir()
    adapter = replace({"prusa": prusa, "superslicer": superslicer}[slicer].ADAPTER,
                      destination=lambda: live, running=lambda: False)
    name = "Spoolwarden 1 ABS.ini"
    hub = b"filament_type = ABS\ntemperature = 250\nbed_temperature = 100\n"
    first = b"first_layer_temperature = 250\nfirst_layer_bed_temperature = 100\n"
    older = replace(adapter, complete=None)         # as an earlier Slicer Sync installed it
    assert install(older, {name: hub}, state, apply=True) == {name: "create"}
    assert install(adapter, {name: hub}, state, apply=True) == {name: "update"}     # not the user's change
    assert (live / name).read_bytes() == hub + first
    assert install(adapter, {name: hub}, state, apply=True) == {name: "unchanged"}
    assert install(adapter, {name: hub + first}, state, apply=True) == {name: "unchanged"}   # nothing twice
    row = {"target": slicer, "format": "ini", "schema_version": 1, "files": 1, "manifest_sha256": "0" * 64}
    staged = stage(store.AppDirs(tmp_path), slicer, {name: hub}, row, adapter.complete)
    assert (staged / name).read_bytes() == hub + first


def test_superseded_backup_retained_until_last_preset_changes(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    state = tmp_path / "state"
    adapter = NativeAdapter("extra", "ini", 1, lambda: live, lambda: False, lambda *a: None)
    for version in (b"one", b"two"):
        install(adapter, {"A.ini": version, "B.ini": version}, state, apply=True)
    backups = state / "extra-backups"
    install(adapter, {"A.ini": b"three"}, state, apply=True)
    assert {p.read_bytes() for p in backups.iterdir()} == {b"one", b"two"}
    assert restore_previous(adapter, state, "B.ini") == "restore"
    install(adapter, {"B.ini": b"three"}, state, apply=True)
    assert [p.read_bytes() for p in backups.iterdir()] == [b"two"]
    assert restore_previous(adapter, state, "A.ini", apply=True) == "restored"
    assert restore_previous(adapter, state, "A.ini", apply=True) == "restored"


def test_stage_and_negotiation(tmp_path):
    row = {"target": "extra", "format": "json", "schema_version": 1, "version": 1,
           "files": 1, "manifest_sha256": "0" * 64}
    assert negotiate({"stamp": "build1", "exports": [row]}) == ("build1", {"extra": row})
    dirs = store.AppDirs(tmp_path)
    target = stage(dirs, "extra", {"receipt.json": b"{}"}, row)
    assert (target / "receipt.json").read_bytes() == b"{}"
    assert (target / ".receipt.json").is_file()
    with pytest.raises(ValueError):
        stage(dirs, "extra", {"../evil.json": b"{}"}, row)
    with pytest.raises(ValueError):
        negotiate({"stamp": "build1", "exports": [row, row]})


def test_native_restore_preserves_edit_and_validates_backup(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    state = tmp_path / "state"
    adapter = NativeAdapter("extra", "ini", 1, lambda: live, lambda: False, lambda *a: None)
    install(adapter, {"A.ini": b"old"}, state, apply=True)
    install(adapter, {"A.ini": b"new"}, state, apply=True)
    assert restore_previous(adapter, state, "A.ini") == "restore"
    assert restore_previous(adapter, state, "A.ini", apply=True) == "restored"
    assert (live / "A.ini").read_bytes() == b"old"
    (live / "A.ini").write_bytes(b"local")
    assert restore_previous(adapter, state, "A.ini", apply=True) == "conflict"
    assert (live / "A.ini").read_bytes() == b"local"


def test_interrupted_native_update_reconciles_without_replay(tmp_path, monkeypatch):
    live = tmp_path / "live"
    live.mkdir()
    state = tmp_path / "state"
    adapter = NativeAdapter("extra", "ini", 1, lambda: live, lambda: False, lambda *a: None)
    install(adapter, {"A.ini": b"old"}, state, apply=True)
    real = store._write_atomic
    def interrupt(path, data, *args):
        if path == live / "A.ini":
            real(path, data, *args)
            raise OSError("interrupted after replacement")
        return real(path, data, *args)
    monkeypatch.setattr(store, "_write_atomic", interrupt)
    with pytest.raises(OSError):
        install(adapter, {"A.ini": b"new"}, state, apply=True)
    assert reconcile(adapter, state) == "completed"
    assert reconcile(adapter, state, apply=True) == "completed"
    assert install(adapter, {"A.ini": b"new"}, state) == {"A.ini": "unchanged"}


def test_offline_cli_recovery(tmp_path, monkeypatch, capsys):
    from dataclasses import replace
    from sw_sync import __main__ as cli, prusa, sync_slicers

    live = tmp_path / "filament"
    live.mkdir()
    adapter = replace(prusa.ADAPTER, destination=lambda: live, running=lambda: False)
    monkeypatch.setattr(sync_slicers, "native_adapters", lambda: {"prusa": adapter})
    args = ["--localappdata", str(tmp_path), "recover", "--target", "prusa"]
    state = tmp_path / cli.APP / "native-installs"
    versions = [b"filament_type = PLA", b"filament_type = PETG"]
    for version in versions:
        install(adapter, {"A.ini": version}, state, apply=True)
    assert cli.main(args + ["--reconcile"]) == 0
    assert "clean" in capsys.readouterr().out
    assert cli.main(args + ["--restore", "A.ini"]) == 0
    assert (live / "A.ini").read_bytes() == versions[1]
    assert cli.main(args + ["--restore", "A.ini", "--apply"]) == 0
    assert (live / "A.ini").read_bytes() == versions[0]
    (live / "A.ini").write_bytes(b"local changes")
    assert cli.main(args + ["--restore", "A.ini", "--apply"]) == 1
    assert (live / "A.ini").read_bytes() == b"local changes"


def test_native_commands_from_packaged_script_entry(tmp_path, monkeypatch, capsys):
    import runpy
    import sys
    from pathlib import Path
    from sw_sync import __main__ as cli

    for command, message in ((["exports", "--target", "unregistered", "--plan"], "locally supported"),
                             (["recover", "--help"], "--reconcile")):
        monkeypatch.setattr(sys, "argv", ["spoolwarden-sync", "--localappdata", str(tmp_path), *command])
        with pytest.raises(SystemExit) as result:
            runpy.run_path(str(Path(cli.__file__)), run_name="__main__")
        assert result.value.code == (1 if command[0] == "exports" else 0)
        assert message in capsys.readouterr().out


@pytest.mark.parametrize("listed, want", [("prusa-slicer.exe", True), ("prusa-slicer-console.exe", True), ("", False)])
def test_prusaslicer_running_sees_both_windows_programs(monkeypatch, listed, want):
    from sw_sync import prusa, studio

    monkeypatch.setattr(prusa.sys, "platform", "win32")
    monkeypatch.setattr(studio, "_tasklist", lambda image: image if image == listed else "")
    assert prusa.running() is want


@pytest.mark.parametrize("target, name", [("prusa", "PrusaSlicer"), ("superslicer", "SuperSlicer")])
def test_cli_refusal_names_the_open_slicer(tmp_path, monkeypatch, capsys, target, name):
    from dataclasses import replace
    from types import SimpleNamespace
    from sw_sync import __main__ as cli, store, sync_slicers

    live = tmp_path / "filament"
    live.mkdir()
    adapter = replace(sync_slicers.native_adapters()[target], destination=lambda: live, running=lambda: True)
    monkeypatch.setattr(sync_slicers, "native_adapters", lambda: {target: adapter})
    monkeypatch.setattr(store, "load_config", lambda _: {"host": "hub", "fp": "pin"})
    monkeypatch.setattr(store, "active_token", lambda _: "paired")
    row = {"target": target, "format": "ini", "files": 1, "version": 1, "schema_version": 1,
           "manifest_sha256": "0" * 64}
    hub = SimpleNamespace(export_state=lambda: {"stamp": "1", "exports": [row]},
                          export=lambda *args, **kwargs: {"Spoolwarden 1 PLA.ini": b"filament_type = PLA\n"})
    monkeypatch.setattr(cli.client, "Client", lambda *args: hub)

    assert cli.cmd_exports(store.AppDirs(tmp_path / "pc-sync"), target, native=True, apply=True) == 1
    assert f"close {name} before installing" in capsys.readouterr().out
    assert not list(live.iterdir())


@pytest.mark.parametrize("status, code, words", [
    (401, "pc_login_required", "this Hub requires a user sign-in; run 'spoolwarden-sync login'"),
    (401, "session_expired", "your session has expired; run 'spoolwarden-sync login'"),
    (409, "other_pc", "another PC is the sync PC for this server (the Hub's reason); unpair it on the server"),
    (500, "internal", "Could not prepare slicer export. Check pairing")])
def test_a_refused_export_says_what_the_other_commands_say(tmp_path, monkeypatch, capsys, status, code, words):
    from types import SimpleNamespace
    from sw_sync import __main__ as cli, client, store

    def refuse():
        raise client.ApiError(status, code, "the Hub's reason")

    dirs = store.AppDirs(tmp_path / "app")
    dirs.ensure()
    store.save_config(dirs, {"host": "hub", "port": 8710, "fp": "a" * 64})
    monkeypatch.setattr(store, "active_token", lambda _dirs: "t")
    monkeypatch.setattr(cli, "_sync_client", lambda *_a, **_kw: SimpleNamespace(export_state=refuse))
    assert cli.cmd_exports(dirs, None) == 1
    assert words in capsys.readouterr().out


@pytest.mark.parametrize("apply", [False, True])
def test_an_export_beside_another_run_names_that_run(tmp_path, capsys, apply):
    from sw_sync import __main__ as cli

    dirs = store.AppDirs(tmp_path / "pc-sync")
    with store.single_instance(dirs):
        assert cli.cmd_exports(dirs, "prusa", native=True, apply=apply) == 1
    out = capsys.readouterr().out
    assert "Another sync run is in progress" in out and "Check pairing" not in out, out

"""Small installer and wording mends that need no database."""
from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm, hostlayout, modules, pairing, report
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import cluster, conversion_preflight, conversion_recovery
from spoolwarden.enterprise.store.restore import situation

ROOT = Path(__file__).resolve().parents[2]  # the repository


def test_the_report_lists_versions_in_number_order(monkeypatch):
    devices = [{"version": "0.10.0"}, {"version": "0.9.0"}]  # two clients of one kind
    monkeypatch.setattr(pairing, "devices", lambda: devices)
    monkeypatch.setattr(pairing, "device_type", lambda d: "pc")
    assert report._devices_section() == ["pc: 2 (versions: 0.9.0, 0.10.0)"]


@pytest.mark.skipif(sys.platform == "win32", reason="runs a piece of install.sh")
def test_the_recorded_release_is_the_highest_of_the_folders(tmp_path):
    text = (ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    piece = text.split("# the installed release, kept outside the venv")[1].split("\nbegin_program_files")[0]
    piece = piece.split("\n", 1)[1]  # the rest of the comment's first line
    for version in ("0.9.0", "0.10.0"):
        (tmp_path / "venv/lib/python3.12/site-packages" / f"spoolwarden-{version}.dist-info").mkdir(parents=True)
    env = {"VENV": str(tmp_path / "venv"), "OPT": str(tmp_path), "PATH": "/usr/bin:/bin"}  # what the piece reads
    subprocess.run(["bash", "-euo", "pipefail", "-c", piece], env=env, check=True)
    assert (tmp_path / "installed-release").read_text() == "0.10.0\n"


def test_a_stopped_preset_build_is_not_a_failed_unit():
    unit = (ROOT / f"install/systemd/{hostlayout.BUILD_UNIT}").read_text(encoding="utf-8")
    assert "\nSuccessExitStatus=SIGTERM\n" in unit


def test_leftover_rows_are_told_briefly_with_one_way_out(monkeypatch):
    tables = tuple(f"sw.t{n:02d}" for n in range(25))  # as many as the run that was seen
    db = SimpleNamespace(cutover_row=False, major=18, owner="o", expected_owner="o", encoding="UTF8",
                         collation="C.UTF-8", provider="c", missing_roles=(), schema=1, missing_tables=(),
                         leftovers=tables)
    refusals = list(conversion_preflight._database_refusals(SimpleNamespace(database=db, remote=False), 1, (18,)))
    found = next(r for r in refusals if r.code == "leftovers")
    assert found.message == "Rows from an earlier conversion are still in: sw.t00, sw.t01, sw.t02 and 22 more tables."
    assert found.action.startswith("Take them out with `sudo spoolwarden datastore migrate --abandon`")

    monkeypatch.setattr(dm, "read_mode", lambda: SimpleNamespace(mode=dm.LEGACY_SPLIT))
    monkeypatch.setattr(conversion_preflight, "check", lambda live: SimpleNamespace(refusals=(found,)))
    with pytest.raises(Exception) as told:
        conversion_recovery.start(object(), accept=lambda report: True)
    assert told.value.says_next  # so --resume is not offered beside it


@pytest.mark.parametrize("had, drop, left", [(False, True, False), (True, True, True), (False, False, True)])
def test_a_database_xml_made_for_a_refused_switch_on(monkeypatch, tmp_path, had, drop, left):
    path = tmp_path / "database.xml"
    if had:
        path.write_text("old")
    info = SimpleNamespace(major=18, port=5432, running=True)
    monkeypatch.setattr(cluster, "cluster_info", lambda **kw: info)
    for name in ("ensure_socket_group_and_dir", "mend_createcluster_conf", "set_start_conf", "_call_run",
                 "_include_conf_d", "run_bootstrap"):
        monkeypatch.setattr(cluster, name, lambda *a, **k: None)
    monkeypatch.setattr(cluster, "_apply_managed_config", lambda *a, **k: (False, False, False))
    monkeypatch.setattr(cluster, "write_local_database_xml", lambda *a, **k: path.write_text("new") > 0)

    def refuse():
        error = RuntimeError("stopped")
        error.drop_new_database_xml = drop
        raise error

    with pytest.raises(RuntimeError):
        cluster.provision_local_cluster(root=tmp_path, run=lambda *a, **k: None, db_xml_path=path,
                                        before_bootstrap=refuse)
    assert path.exists() is left


@pytest.mark.parametrize("stop, drop, words", [
    (("a finished move", "datastore verify", False), True, "datastore verify"),
    (("a restore left", "restore --abandon", True), False, "goes on with its files until it next starts"),
])
def test_the_switch_on_stop_says_what_the_next_start_does(monkeypatch, stop, drop, words):
    monkeypatch.setattr(situation, "switch_on_stop", lambda: stop)
    monkeypatch.setattr(modules, "save_enterprise", lambda on: None)
    with pytest.raises(executor.ApplyError) as told:
        executor._refuse_over_a_restore(True)
    assert told.value.drop_new_database_xml is drop
    assert words in f"{told.value} {told.value.fix}"


@pytest.mark.parametrize("had", [False, True])
def test_a_cutover_row_stop_names_a_command_only_while_it_finds_the_row(monkeypatch, tmp_path, had):
    path = tmp_path / "database.xml"
    if had:
        path.write_text("old")
    info = SimpleNamespace(major=18, port=5432, running=True)
    monkeypatch.setattr(cluster, "cluster_info", lambda **kw: info)
    for name in ("ensure_socket_group_and_dir", "mend_createcluster_conf", "set_start_conf", "_call_run",
                 "_include_conf_d", "run_bootstrap"):
        monkeypatch.setattr(cluster, name, lambda *a, **k: None)
    monkeypatch.setattr(cluster, "_apply_managed_config", lambda *a, **k: (False, False, False))
    monkeypatch.setattr(cluster, "write_local_database_xml", lambda *a, **k: path.write_text("new") > 0)
    monkeypatch.setattr(situation, "switch_on_stop", lambda: ("a finished move", "datastore verify", False))
    monkeypatch.setattr(modules, "save_enterprise", lambda on: None)
    with pytest.raises(executor.ApplyError) as told:
        cluster.provision_local_cluster(root=tmp_path, run=lambda *a, **k: None, db_xml_path=path,
                                        before_bootstrap=lambda: executor._refuse_over_a_restore(True))
    # a database.xml of this run is removed: verify would show a consistent HOME, and no row
    assert ("datastore verify" in told.value.fix, "free again" in told.value.fix) == (had, not had), told.value.fix

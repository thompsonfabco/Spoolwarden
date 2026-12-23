"""The faults a converted installation showed on a test machine: root's print-management commands pass the gate with
root's own database roles, the phone web app reads nothing its role may not, a drop-in folder is readable whatever the
caller's umask, a second apply says so, and an inventory in maintenance answers 503 in plain words."""
from __future__ import annotations

import json
import os
import stat

import pytest

from spoolwarden import cli, config, datastore_mode, moved_store
from spoolwarden.api import middleware
from spoolwarden.apply import executor, systemd_units
from spoolwarden.apply.plan import Action
from spoolwarden.cli import context
from spoolwarden.enterprise import service_accounts
from spoolwarden.enterprise.policy import store as policy_store
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.inventory_client import MAINTENANCE_CODE, InventoryError
from spoolwarden.plugins.print_management import service
from spoolwarden.web.intake.app import IntakeApp

REFUSED = ("authentication failed", "permission denied")   # what PostgreSQL logs when a process asks as the wrong role
UNAVAILABLE = "requires an available Enterprise PostgreSQL store"    # the gate's answer when its read fails
FLAGS = {"server": True, "enterprise": True, "print_management": True}  # the feature flags print management needs
# each print-management command that runs as root and asks the gate; {file} is an empty JSON document
ROOT_COMMANDS = [
    ["inventory-authority"],
    ["scope-policy"],
    ["review-material", "--file", "{file}"],
    ["admission-anchor"],
    ["admission-anchor", "--recover"],
    ["gateway-client", "list"],
    ["gateway-qualification", "show"],
    ["drain"],
    ["end-drain"],
]


@pytest.fixture
def refused_by_database(pg_cluster):
    """The logins and reads PostgreSQL refused since the test began."""
    start = pg_cluster.log_path.stat().st_size

    def read():
        with pg_cluster.log_path.open("rb") as log:
            log.seek(start)
            return [ln for ln in log.read().decode("utf-8", "replace").splitlines() if any(r in ln for r in REFUSED)]

    return read


@pytest.fixture
def root_machine(epg_root, tmp_path, monkeypatch):
    """A converted installation as root's command line sees it, print management on and approved."""
    for name in ("state", "opt", "web"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(moved_store, "_NAMED", "helper")      # what a process of user root is taken for
    monkeypatch.setattr(policy_store, "_is_root", lambda: True)
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(service_accounts, "_require_root", lambda *a, **kw: None)
    cfg = {"modules": dict(FLAGS), "print_management": {"profile": "full_production"}}
    config.save(cfg)
    marker = config.paths().etc / config.PRINT_MANAGEMENT_MARKER
    marker.write_bytes(service.policy_record(config.load()))
    return config.load()


@pytest.mark.datastore_record
@pytest.mark.parametrize("command", ROOT_COMMANDS, ids=lambda c: "-".join(c).replace("-{file}", ""))
def test_a_root_command_passes_the_gate_with_roots_own_roles(command, root_machine, refused_by_database, tmp_path,
                                                             capsys):
    document = tmp_path / "empty.json"
    document.write_text("{}")
    try:
        cli.main(["print-management", *[str(document) if a == "{file}" else a for a in command]])
    except SystemExit:
        pass
    said = capsys.readouterr()
    assert UNAVAILABLE not in said.out + said.err
    assert refused_by_database() == []


@pytest.mark.datastore_record
def test_a_converted_installation_ends_its_drain(root_machine, refused_by_database, monkeypatch, capsys):
    cfg = config.load()
    cfg["print_management"]["draining"] = True
    config.save(cfg)
    assert config.load()["print_management"]["draining"] is True
    capsys.readouterr()
    assert cli.main(["print-management", "end-drain"]) == 0, capsys.readouterr()
    assert config.load()["print_management"]["draining"] is False
    assert config.print_management_activation() == service.policy_record(config.load())
    assert not refused_by_database()


@pytest.mark.datastore_record
def test_the_gate_and_the_drain_check_ask_as_root(root_machine, refused_by_database):
    assert service.require_capability("core", during_drain=True)
    before = dict(root_machine, print_management={"profile": "full_production", "draining": True})
    after = dict(root_machine, modules=dict(FLAGS, print_management=False))
    service.validate_transition(before, after)      # nothing is left to drain on this machine
    assert refused_by_database() == []


@pytest.mark.skipif(os.name == "nt", reason="file modes are Linux's")
def test_a_drop_in_folder_is_readable_whatever_the_callers_umask(tmp_path, monkeypatch):
    def write(ex, *_args):
        for name in ("new.service.d", "old.service.d"):
            ex.write(f"/etc/systemd/system/{name}/50-x.conf", b"[Service]\n", 0o644)
        (ex.root / "made").mkdir()

    monkeypatch.setattr(executor, "_execute", write)
    old = tmp_path / "etc/systemd/system/old.service.d"     # one an earlier apply made under a strict umask
    old.mkdir(parents=True)
    old.chmod(0o700)
    before = os.umask(0o077)
    try:
        executor.execute([], root=tmp_path, resources=tmp_path)
        assert os.umask(0o077) == 0o077     # the caller's own umask is back
    finally:
        os.umask(before)
    for folder in ("etc/systemd/system/new.service.d", "etc/systemd/system/old.service.d", "made"):
        assert stat.S_IMODE((tmp_path / folder).stat().st_mode) == 0o755, folder


def test_a_second_apply_says_that_another_one_is_running(tmp_path, monkeypatch, capsys):
    def busy(*_a, **_kw):
        raise datastore_mode.TransitionBusy()

    monkeypatch.setattr(datastore_mode, "apply_transition_lock", busy)
    monkeypatch.setattr(datastore_mode, "windows", lambda: False)
    ex = systemd_units._Exec(lambda cmd: None, tmp_path, tmp_path)
    ex.dry = False
    with pytest.raises(systemd_units.ApplyError):
        executor._apply_lock(ex, [Action("datastore_record", None)])
    said = capsys.readouterr()
    text = said.out + said.err
    assert "another Spoolwarden apply, update or migration is running and nothing was changed" in text
    assert "datastore clear" not in text


def _maintenance() -> InventoryError:
    return InventoryError("... -> 503: Inventory maintenance is in progress", status=503,
                         body={"code": MAINTENANCE_CODE})


@pytest.mark.parametrize("answer", [
    middleware._to_response,
    lambda e: IntakeApp._handle_api_exception(object.__new__(IntakeApp), None, e),
], ids=["phone", "web"])
def test_an_inventory_in_maintenance_answers_503_in_plain_words(answer):
    response = answer(_maintenance())
    body = json.loads(response.body)
    assert response.status_code == 503
    assert "The inventory is being maintained. Try again in a minute." in json.dumps(body)
    assert "inventory_maintenance" in json.dumps(body) and "503:" not in json.dumps(body)

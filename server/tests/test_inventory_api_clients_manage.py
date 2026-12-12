"""NI-14-02: managing the API client list: `inventory api-clients` on the command line, the console screen and its
routes, the helper op `inventory_api_clients`, and the apps' read-only Hub route. `sync_clients` is replaced, so no
listener or unit is touched."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from test_setup_page import CODE, H, app, client, env, helper, make, manager, post  # noqa: F401

from spoolwarden import cli, config, inventory_api_clients as clients, moonraker_takeover, pairing
from spoolwarden import helper as setup_helper
from spoolwarden.api import create_app
from spoolwarden.helper import access, dispatch, ops_system, protocol
from spoolwarden.helper.protocol import Refused
from spoolwarden.inventory_client import InventoryClient

STATIC = Path(clients.__file__).parent / "setup_static"      # the console scripts
HOME_ADDR = "192.168.1.40"      # a client address used throughout


@pytest.fixture
def synced(monkeypatch):
    """Replaces the listener sync; the list of lists it was called with."""
    calls = []
    monkeypatch.setattr(moonraker_takeover, "sync_clients", lambda cfg, lst: calls.append(lst))
    return calls


@pytest.fixture
def wide(env):
    """The console's Hub also has the 192.168.x.x addresses of these tests inside web.lan."""
    cfg = config.load()
    cfg["web"] = {**cfg["web"], "lan": ["192.168.0.0/16", "192.0.2.0/24"]}
    config.save(cfg)


@pytest.fixture
def root_env(tmp_path, monkeypatch):
    for k, d in (("ETC", "etc"), ("STATE", "state"), ("OPT", "opt")):
        monkeypatch.setenv(f"FK_{k}", str(tmp_path / d))
        (tmp_path / d).mkdir()
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setenv("COLUMNS", "120")
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(pairing, "local_ips", lambda: ["192.0.2.10"])
    return tmp_path


def run(capsys, argv):
    try:
        rc = cli.main(argv)
    except SystemExit as e:
        rc = e.code
    got = capsys.readouterr()
    return rc, got.out, got.err


def flat(text):
    """`text` with its line breaks and runs of spaces folded, so a wrapped sentence can be searched for."""
    return " ".join(text.split())


# ---------- command line ----------

def test_list_on_an_empty_hub_says_so_and_states_the_two_rules(root_env, capsys):
    rc, out, _ = run(capsys, ["inventory", "api-clients", "list"])
    assert rc == 0 and "No tools are listed" in out
    assert "send no credentials" in out and "only read" in out
    assert clients.PRINTER_RULE in flat(out)

def test_list_says_when_the_file_cannot_be_read_or_is_broken(root_env, capsys, monkeypatch):
    clients.path().parent.mkdir(parents=True, exist_ok=True)
    clients.path().write_bytes(b"<not the list")
    rc, out, err = run(capsys, ["inventory", "api-clients", "list"])
    assert rc == 1 and "could not be read" in err and "No tools are listed" not in out
    monkeypatch.setattr(clients, "load", lambda file=None: (_ for _ in ()).throw(PermissionError("denied")))
    rc, out, err = run(capsys, ["inventory", "api-clients", "list"])
    assert rc == 1 and "could not be read" in err and "denied" in err and "No tools are listed" not in out


def test_add_list_role_remove_round_trip(root_env, synced, capsys):
    rc, out, _ = run(capsys, ["inventory", "api-clients", "add", HOME_ADDR, "--name", "Home Assistant"])
    assert rc == 0 and "send no credentials" in out and "only read" in out and clients.PRINTER_RULE in flat(out)
    assert clients.read().find(HOME_ADDR).role == "read"           # N3: a new client reads only
    assert run(capsys, ["inventory", "api-clients", "add", "192.168.1.0/28", "--name", "Labels"])[0] == 0
    assert clients.read().find("192.168.1.0/28").role == "read"
    rc, out, _ = run(capsys, ["inventory", "api-clients", "role", "192.168.1.0/28", "read-write"])
    assert rc == 0 and clients.PRINTER_RULE in flat(out)
    rc, out, _ = run(capsys, ["inventory", "api-clients", "list"])
    assert rc == 0 and f"{HOME_ADDR}  read  Home Assistant" in out and "192.168.1.0/28  read-write  Labels" in out
    doc = json.loads(run(capsys, ["--json", "inventory", "api-clients", "list"])[1].strip().splitlines()[0])
    assert [c["address"] for c in doc["clients"]] == [HOME_ADDR, "192.168.1.0/28"]
    assert run(capsys, ["inventory", "api-clients", "role", HOME_ADDR, "read-write"])[0] == 0
    assert clients.read().find(HOME_ADDR).role == "read-write"
    assert run(capsys, ["inventory", "api-clients", "remove", HOME_ADDR])[0] == 0
    assert clients.read().find(HOME_ADDR) is None and len(synced) == 5      # each change brought the listener along


def test_a_refused_change_prints_its_sentence_exits_1_and_writes_nothing(root_env, synced, capsys):
    rc, _, err = run(capsys, ["inventory", "api-clients", "add", "8.8.8.8", "--name", "x"])
    assert rc == 1 and "home network" in err and not clients.path().exists() and synced == []
    run(capsys, ["inventory", "api-clients", "add", HOME_ADDR, "--name", "A"])
    rc, _, err = run(capsys, ["inventory", "api-clients", "add", HOME_ADDR, "--name", "B"])
    assert rc == 1 and "already listed" in err
    rc, _, err = run(capsys, ["inventory", "api-clients", "remove", "192.168.1.99"])
    assert rc == 1 and err.strip()
    assert run(capsys, ["inventory", "api-clients", "role", HOME_ADDR, "admin"])[0] == 2     # argparse refuses the role
    assert run(capsys, ["inventory", "api-clients", "add", "192.168.1.41", "--name", "C", "--role", "read-write"])[0] == 2   # add takes no role
    assert run(capsys, ["inventory", "api-clients", "add", "192.168.1.41"])[0] == 2          # a name is required
    rc, _, err = run(capsys, ["inventory", "api-clients", "add", "192.168.1.41", "--name", " "])
    assert rc == 1 and "name" in err and clients.read().find("192.168.1.41") is None
    rc, _, err = run(capsys, ["inventory", "api-clients", "add", "100.64.1.1", "--name", "Tail"])      # private, but outside web.lan
    assert rc == 1 and "home network" in err and clients.read().find("100.64.1.1") is None


def test_a_hub_not_yet_on_the_built_in_inventory_says_the_list_takes_effect_later(root_env, synced, capsys):
    rc, out, _ = run(capsys, ["inventory", "api-clients", "add", HOME_ADDR, "--name", "A"])
    assert rc == 0 and clients.NOT_SERVED in flat(out) and clients.read().find(HOME_ADDR) is not None      # still saved
    config.save({"inventory_backend": "native"})
    rc, out, _ = run(capsys, ["inventory", "api-clients", "add", "192.168.1.41", "--name", "B"])
    assert rc == 0 and clients.NOT_SERVED not in flat(out)
    assert clients.pending_note(clients.read()) is None
    r = ops_system._inventory_api_clients({"change": "add", "address": "192.168.1.42", "name": "C"})
    assert "note" not in r
    config.save({})
    r = ops_system._inventory_api_clients({"change": "add", "address": "192.168.1.43", "name": "D"})
    assert r["note"] == clients.NOT_SERVED and len(r["clients"]) == 4


def test_the_root_commands_need_root_and_list_does_not(root_env, synced, capsys, monkeypatch):
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    monkeypatch.setattr(cli.context.os, "geteuid", lambda: 1000, raising=False)
    for argv in (["add", HOME_ADDR, "--name", "A"], ["remove", HOME_ADDR], ["role", HOME_ADDR, "read-write"]):
        rc, _, err = run(capsys, ["inventory", "api-clients", *argv])
        assert rc == 3 and "sudo" in err, argv
    assert not clients.path().exists() and synced == []
    assert run(capsys, ["inventory", "api-clients", "list"])[0] == 0


def test_a_listener_that_cannot_follow_says_the_list_was_saved(root_env, capsys, monkeypatch):
    def fail(cfg, lst):
        raise moonraker_takeover.TakeoverError("The listener did not start. Run: sudo spoolwarden modules apply")
    monkeypatch.setattr(moonraker_takeover, "sync_clients", fail)
    rc, _, err = run(capsys, ["inventory", "api-clients", "add", HOME_ADDR, "--name", "A"])
    assert rc == 1 and "list was saved" in err and "modules apply" in err
    assert clients.read().find(HOME_ADDR) is not None


# ---------- helper op ----------

def test_the_op_is_closed_admin_and_named_in_the_access_floor():
    assert "inventory_api_clients" in setup_helper.OPS and "inventory_api_clients" in access._BREAK_GLASS_OPS
    assert dispatch._ACCESS_RULES["inventory_api_clients"].min_role == "administrator"


def test_the_op_calls_change_with_the_right_arguments(root_env, monkeypatch):
    seen = []
    def fake(op, address, *, name="", role=None, file=None, sync=True):
        assert sync is False            # RTA-X0006: the listener follows in the apply job, not in the helper
        seen.append((op, address, name, role))
        return clients.EMPTY
    monkeypatch.setattr(clients, "change", fake)
    ops_system._inventory_api_clients({"change": "add", "address": HOME_ADDR, "name": "HA"})
    ops_system._inventory_api_clients({"change": "remove", "address": HOME_ADDR})
    ops_system._inventory_api_clients({"change": "role", "address": HOME_ADDR, "role": "read"})
    assert seen == [("add", HOME_ADDR, "HA", None), ("remove", HOME_ADDR, "", None), ("role", HOME_ADDR, "", "read")]


@pytest.mark.parametrize("req", [
    {"change": "wipe", "address": HOME_ADDR}, {}, {"change": "add"}, {"change": "add", "address": HOME_ADDR, "name": "A", "role": "admin"},
    {"change": "add", "address": HOME_ADDR, "name": "A", "role": "read-write"},      # N3: adding takes no role
    {"change": "add", "address": HOME_ADDR, "name": "A", "role": "read"},
    {"change": "add", "address": "100.64.1.1", "name": "A"},      # private, but outside web.lan
    {"change": "role", "address": HOME_ADDR}, {"change": "add", "address": HOME_ADDR, "name": "   "},
    {"change": "add", "address": "8.8.8.8", "name": "A"}, {"change": "add", "address": HOME_ADDR, "name": ""},
    {"change": "add", "address": "192.168.1.1/24", "name": "A"},
])
def test_bad_input_is_refused_and_writes_nothing(root_env, synced, req):
    with pytest.raises(Refused) as e:
        ops_system._inventory_api_clients(req)
    assert e.value.status == 400 and not clients.path().exists() and synced == []


def test_the_op_schema_refuses_unknown_fields_and_wrong_types():
    for req in ({"op": "inventory_api_clients", "change": "add", "colour": 1}, {"op": "inventory_api_clients", "address": 5}):
        with pytest.raises(Refused):
            protocol.normalise(req)
    assert protocol.normalise({"op": "inventory_api_clients", "change": "list", "code": "x"})["change"] == "list"


def test_the_list_op_refuses_a_broken_or_unreadable_file_instead_of_answering_empty(root_env, monkeypatch):
    clients.path().parent.mkdir(parents=True, exist_ok=True)
    clients.path().write_bytes(b"<not the list")
    with pytest.raises(Refused) as broken:
        ops_system._inventory_api_clients({"change": "list"})
    assert broken.value.status == 500 and clients.UNREADABLE in broken.value.message
    monkeypatch.setattr(clients, "load", lambda file=None: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(Refused) as unreadable:
        ops_system._inventory_api_clients({"change": "list"})
    assert unreadable.value.status == 500 and "denied" in unreadable.value.message


def test_a_listener_that_cannot_follow_is_answered_with_the_saved_list(root_env, monkeypatch):
    def busy(checked=False):
        raise Refused(409, "the last change is still being applied; wait until it has finished")
    monkeypatch.setattr(ops_system._jobs, "_start_apply", busy)
    r = ops_system._inventory_api_clients({"change": "add", "address": HOME_ADDR, "name": "HA"})
    assert "modules apply" in r["listener_error"] and [c["address"] for c in r["clients"]] == [HOME_ADDR]


def test_x0006_the_helper_saves_the_list_and_the_apply_job_brings_the_listener_in_line(root_env, synced, monkeypatch):
    """The helper's unit may write only its settings folder: the listener's unit, drop-in and policy file are written
    by the apply job (root, unconfined), never by the helper itself (RTA-X0006)."""
    started = []
    monkeypatch.setattr(ops_system._jobs, "_start_apply", lambda checked=False: started.append("apply"))
    config.save({"inventory_backend": "native"})
    r = ops_system._inventory_api_clients({"change": "add", "address": HOME_ADDR, "name": "HA"})
    assert "listener_error" not in r and clients.read().find(HOME_ADDR) is not None
    assert synced == [] and started == ["apply"]



def _jobs_on_systemd(monkeypatch, last=None):
    """A Hub with systemd whose job log says `last` (what `setup_console.jobs.view` answers); the apply start is recorded."""
    from spoolwarden.setup_console import jobs as job_view
    started = []
    monkeypatch.setattr(ops_system._jobs, "_no_systemd", lambda: False)
    monkeypatch.setattr(ops_system._jobs, "_start_apply", lambda checked=False: started.append("apply"))
    view = {"seen": last is not None, "name": None, "running": False, "exit": None, "lost": False, **(last or {})}
    monkeypatch.setattr(job_view, "view", lambda start, **k: view)
    return started


def test_x0006_a_change_says_the_listener_follows_once_the_apply_job_has_run(root_env, synced, monkeypatch):
    """The listener follows the saved list only when the apply job that just started has ended: the reply says so,
    so a removed client is not taken as gone at once (RTA-X0006 review, note 5)."""
    started = _jobs_on_systemd(monkeypatch)
    config.save({"inventory_backend": "native"})
    r = ops_system._inventory_api_clients({"change": "add", "address": HOME_ADDR, "name": "HA"})
    assert started == ["apply"] and "apply job" in r["listener_error"] and "modules apply" in r["listener_error"]


@pytest.mark.parametrize("last, says", [
    ({"name": "apply", "running": True}, "is running"),
    ({"name": "apply", "exit": 1}, "ended with an error (exit 1)"),
    ({"name": "apply", "lost": True}, "stopped before its end"),
])
def test_x0006_the_list_shows_an_apply_job_that_is_running_or_failed(root_env, synced, monkeypatch, last, says):
    _jobs_on_systemd(monkeypatch, last)
    r = ops_system._inventory_api_clients({"change": "list"})
    assert says in r["listener_error"]


@pytest.mark.parametrize("last", [None, {"name": "apply", "exit": 0}, {"name": "backup", "exit": 1}])
def test_x0006_the_list_says_nothing_after_a_good_apply_or_another_job(root_env, synced, monkeypatch, last):
    _jobs_on_systemd(monkeypatch, last)
    assert "listener_error" not in ops_system._inventory_api_clients({"change": "list"})


# ---------- console ----------

def test_the_console_routes_go_through_the_helper_with_the_code(env, wide, app, helper, synced):
    config.save({k: v for k, v in config.load_raw().items() if k not in ("inventory_backend", "inventory_url")})   # a Hub not on the built-in inventory yet
    c = client(app)
    r = post(c, "inventory/api-clients/add", {"address": HOME_ADDR, "name": "HA"})
    assert r.status_code == 200, r.text
    assert r.json()["clients"] == [{"address": HOME_ADDR, "name": "HA", "role": "read"}]       # a new client reads only
    assert r.json()["note"] == clients.NOT_SERVED          # this Hub is not on the built-in inventory yet
    r = post(c, "inventory/api-clients/role", {"address": HOME_ADDR, "role": "read-write"})
    assert r.json()["clients"][0]["role"] == "read-write"
    assert post(c, "inventory/api-clients/list").json()["clients"][0]["address"] == HOME_ADDR
    assert post(c, "inventory/api-clients/remove", {"address": HOME_ADDR}).json()["clients"] == []
    assert helper.calls == ["inventory_api_clients"] * 4
    assert synced == [] and len(env) == 3          # each change starts the apply job (env records it), list does not


def test_the_console_routes_need_the_setup_code_and_show_no_address_without_it(wide, app, helper, synced):
    c = client(app)
    post(c, "inventory/api-clients/add", {"address": HOME_ADDR, "name": "HA"})
    for path, body in (("list", {}), ("add", {"address": HOME_ADDR, "name": "B"}), ("remove", {"address": HOME_ADDR}), ("role", {"address": HOME_ADDR, "role": "read"})):
        r = post(c, "inventory/api-clients/" + path, body, code=None)
        assert r.status_code in (401, 403) and HOME_ADDR not in r.text, path
        assert post(c, "inventory/api-clients/" + path, body, code="00000000").status_code in (401, 403)
    assert c.get("/setup/api/inventory/api-clients", headers=H).status_code in (404, 405)       # no code-free read here
    assert len(clients.read().clients) == 1


def test_the_console_refuses_bad_input_with_a_sentence(wide, app, synced):
    c = client(app)
    r = post(c, "inventory/api-clients/add", {"address": "8.8.8.8", "name": "x"})
    assert r.status_code == 400 and "home network" in r.json()["error"]
    assert post(c, "inventory/api-clients/add", {"address": 5, "name": "x"}).status_code == 400
    assert post(c, "inventory/api-clients/role", {"address": HOME_ADDR, "role": "admin"}).status_code == 400
    assert post(c, "inventory/api-clients/add", {"address": HOME_ADDR, "name": "x", "role": "read-write"}).status_code == 400
    assert post(c, "inventory/api-clients/add", {"address": HOME_ADDR, "name": ""}).status_code == 400
    assert not clients.path().exists() and synced == []


def test_the_screen_is_loaded_and_says_the_two_sentences():
    js = (STATIC / "setup_inventory_api_clients.js").read_text(encoding="utf-8")
    assert '"data-screen": "api-clients"' in js and "send no credentials" in js and "only read" in js
    assert "exact address" in js and "client_role" not in js and "role: role" not in js      # no role on add; the printer rule is said
    assert "apiClientsScreen()" in (STATIC / "setup_inventory_screens.js").read_text(encoding="utf-8")


# ---------- Hub route ----------

@pytest.fixture
def hub(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}})
    return TestClient(create_app(sm=InventoryClient("http://127.0.0.1:9")))     # the route never asks the inventory


def test_the_hub_route_needs_a_paired_device_like_the_state_route(hub):
    assert hub.get("/api/inventory/api-clients").status_code == 401
    assert hub.get("/api/inventory/state").status_code == 401


def test_the_hub_route_answers_the_contract_shape(hub):
    auth = {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue().code)}
    assert hub.get("/api/inventory/api-clients", headers=auth).json() == {"clients": [], "count": 0, "console_path": "#inventory/api-clients"}
    one = clients.add(clients.EMPTY, HOME_ADDR, "HA")
    clients.save(clients.set_role(clients.add(one, "192.168.1.0/28", "Labels"), "192.168.1.0/28", "read-write"))
    r = hub.get("/api/inventory/api-clients", headers=auth)
    assert r.json() == {"clients": [{"name": "HA", "role": "read"}, {"name": "Labels", "role": "read-write"}], "count": 2,
                        "console_path": "#inventory/api-clients"}
    assert "address" not in r.text and "192.168" not in r.text          # the list is the access control: no address leaves here


def test_the_hub_route_has_no_write_twin(hub):
    auth = {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue().code)}
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert hub.request(method, "/api/inventory/api-clients", headers=auth).status_code in (404, 405)


def test_the_hub_route_says_a_broken_or_unreadable_list_is_one_not_empty(hub, monkeypatch):
    auth = {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue().code)}
    clients.path().write_bytes(b"<not xml")
    r = hub.get("/api/inventory/api-clients", headers=auth)
    assert r.status_code == 500 and r.json()["error"] == "api_clients_unreadable" and "clients" not in r.json()     # not 404/405: the apps read those as "no such route"
    assert clients.UNREADABLE in r.json()["message"]
    clients.path().unlink()
    monkeypatch.setattr(clients, "load", lambda file=None: (_ for _ in ()).throw(PermissionError("denied")))
    r = hub.get("/api/inventory/api-clients", headers=auth)
    assert r.status_code == 500 and "clients" not in r.json() and "PermissionError" in r.json()["message"]

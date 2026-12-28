"""`security.mdns`: the network advert is written or removed by the apply job and by a port change; avahi-daemon
stays on, so `<hub>.local` goes on working.

`security.private_only`: a saved false gives the Hub's unit an any-address drop-in while Enterprise is off."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest
from test_apply_exec import Recorder, _res
from test_hubport import _hub, states
from test_setup_page import CODE, env  # noqa: F401

from spoolwarden import apply, cli, config, datastore_mode, hostaddr, hubport, port_handoff, setting_keys
from spoolwarden import helper as setup_helper
from spoolwarden.apply import Action, systemd_units
from spoolwarden.cli import cmd_config, context

ADVERT = systemd_units.AVAHI_FILE.lstrip("/")     # the advert below the test's root
RELOAD = "systemctl reload avahi-daemon"              # what tells the daemon to read its service files again


def _save(block) -> None:
    cfg = config.load()
    cfg["security"] = block
    config.save(cfg)


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A root folder for the system files, with systemd "there" so that the commands reach the fake `run`."""
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "0")
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(tmp_path / "opt"))
    monkeypatch.setattr(apply.executor.shutil, "which", lambda name: None)     # no ufw note
    _res(tmp_path / "opt").rename(tmp_path / "opt" / "resources")
    return tmp_path / "root"


def _write(box, run, port=8710) -> None:
    apply.write_avahi(apply._Exec(run, config.paths().opt / "resources", box), port)


def test_off_removes_the_advert_and_reloads_avahi_without_disabling_it(box):
    _write(box, Recorder())
    assert (box / ADVERT).is_file()
    _save({"mdns": False})
    for _ in range(2):                  # a second run changes nothing
        run = Recorder()
        _write(box, run)
        assert not (box / ADVERT).exists()
        assert run.texts() == ["systemctl enable --now avahi-daemon", RELOAD]


def test_off_restarts_avahi_when_it_will_not_reload(box):
    _save({"mdns": False})
    run = Recorder(fail=("reload",))
    _write(box, run)
    assert run.texts()[-1] == "systemctl restart avahi-daemon"


def test_an_apply_after_one_that_stopped_half_way_ends_in_the_saved_state(box):
    _write(box, Recorder())
    _save({"mdns": False})
    with pytest.raises(subprocess.CalledProcessError):
        _write(box, Recorder(fail=("avahi-daemon",)))
    run = Recorder()
    _write(box, run)
    assert not (box / ADVERT).exists() and RELOAD in run.texts()


@pytest.mark.parametrize("block", [None, {}, "off", [], {"mdns": None}, {"mdns": "off"}, {"mdns": 0}, {"mdns": True}])
def test_a_missing_or_damaged_value_keeps_the_advert(box, block):
    if block is not None:
        _save(block)
    _write(box, Recorder(), port=9000)
    assert (box / ADVERT).read_text(encoding="utf-8") == "<port>9000</port>\n"


def test_config_set_and_the_apply_step_remove_and_bring_back_the_advert(box, monkeypatch):
    monkeypatch.setattr(context, "_no_systemd", lambda: True)      # `config set` without root
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: False)
    cfg = config.load()
    cfg["port"] = 9000
    config.save(cfg)

    def step():
        apply.execute([Action("server_setup", "key")], run=Recorder(), resources=config.paths().opt / "resources",
                      root=box)

    step()
    assert cmd_config.cmd_config_set("security.mdns", "off") == 0
    step()
    assert not (box / ADVERT).exists()
    assert cmd_config.cmd_config_set("security.mdns", "on") == 0
    step()
    assert (box / ADVERT).read_text(encoding="utf-8") == "<port>9000</port>\n"


def test_a_port_change_while_off_writes_no_advert(box):
    _hub()
    _save({"mdns": False})
    hubport.change_port("9000", run=Recorder(), root=box, state=states())
    assert config.load()["port"] == 9000 and not (box / ADVERT).exists()


@pytest.mark.parametrize("stale", [False, True])   # True: switched off, not yet applied
def test_a_failed_port_change_while_off_leaves_no_advert(box, stale):
    _hub()
    if stale:
        _write(box, Recorder())
    _save({"mdns": False})
    with pytest.raises(RuntimeError):
        hubport.change_port("9000", run=Recorder(fail=(f"restart {hubport.HUB_UNIT}",)), root=box, state=states())
    assert config.load()["port"] == 8710 and not (box / ADVERT).exists()


def test_a_failed_port_change_while_on_keeps_the_advert(box):
    _hub()
    _write(box, Recorder())
    with pytest.raises(RuntimeError):
        hubport.change_port("9000", run=Recorder(fail=(f"restart {hubport.HUB_UNIT}",)), root=box, state=states())
    assert (box / ADVERT).read_text(encoding="utf-8") == "<port>8710</port>\n"


def _call(**req):
    return setup_helper.handle({"code": CODE, "client": "192.0.2.20", **req})


@pytest.mark.parametrize("value", [False, True])
def test_the_helper_saves_it_and_starts_one_apply(env, value):  # noqa: F811
    answer = _call(op="general", key="security.mdns", value=value)
    assert answer["ok"] and answer["applies"] is True and answer["restarts"] is False
    assert config.load()["security"]["mdns"] is value and env == [True]
    assert systemd_units.mdns_on(config.load()) is value


@pytest.mark.parametrize("value", ["off", "false", 0, 1, None])
def test_the_helper_refuses_a_value_that_is_not_true_or_false(env, value):  # noqa: F811
    before = config.load()
    answer = _call(op="general", key="security.mdns", value=value)
    assert answer["ok"] is False and answer["status"] == 400
    assert config.load() == before and env == []


# ---------------------------------------------------------------- security.private_only

DROPIN = systemd_units.HUB_OPEN_DROPIN.lstrip("/")     # the any-address drop-in below the test's root
OPEN_TEXT = "[Service]\nIPAddressAllow=any\n"          # all it says
PUBLIC = "203.0.113.5"                                 # an address outside the home networks
# each saved `security` block: only a saved false opens the Hub
BLOCKS = [{"private_only": False}, {"private_only": True}, {}, None, {"private_only": "off"}, {"private_only": 0}, "off", []]


def _enterprise(on: bool) -> None:
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": on}
    config.save(cfg)


def _open_step(box, run=None) -> None:
    apply.write_hub_open_dropin(apply._Exec(run or Recorder(), config.paths().opt / "resources", box))


@pytest.mark.parametrize("enterprise", [False, True])
@pytest.mark.parametrize("block", BLOCKS)
def test_the_drop_in_is_there_only_for_a_saved_false_with_enterprise_off(box, block, enterprise):
    _enterprise(enterprise)
    if block is not None:
        _save(block)
    (box / DROPIN).parent.mkdir(parents=True)
    (box / DROPIN).write_text(OPEN_TEXT, encoding="utf-8")      # one left by an earlier apply
    opens = block is BLOCKS[0] and not enterprise       # by identity: 0 equals False
    for _ in range(2):                  # a second apply changes nothing
        _open_step(box)
        assert (box / DROPIN).exists() is opens
        assert not opens or (box / DROPIN).read_text(encoding="utf-8") == OPEN_TEXT


def test_an_enterprise_database_keeps_the_hub_closed_whatever_the_module_says(box, monkeypatch):
    _save({"private_only": False})
    cfg = config.load()
    assert hostaddr.hub_open(cfg)
    monkeypatch.setattr(datastore_mode, "read_mode", lambda *a: SimpleNamespace(mode=datastore_mode.ENTERPRISE_PG))
    assert not hostaddr.hub_open(cfg)


def test_the_administrators_drop_in_is_left_alone(box):
    own = (box / DROPIN).parent / "override.conf"
    own.parent.mkdir(parents=True)
    own.write_bytes(b"[Service]\nIPAddressAllow=198.51.100.0/24\n")
    for value in (False, True, False):
        _save({"private_only": value})
        _open_step(box)
        assert own.read_bytes() == b"[Service]\nIPAddressAllow=198.51.100.0/24\n"
        assert (box / DROPIN).exists() is not value


def test_config_set_and_the_apply_step_open_and_close_the_hub(box, monkeypatch, capsys):
    monkeypatch.setattr(context, "_no_systemd", lambda: True)
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: False)
    cfg = config.load()
    cfg["server_name"] = "Workshop"
    config.save(cfg)

    def step():
        apply.execute([Action("server_setup", "")], run=Recorder(), resources=config.paths().opt / "resources",
                      root=box)

    step()
    assert not (box / DROPIN).exists()
    capsys.readouterr()
    assert cmd_config.cmd_config_set("security.private_only", "off") == 0
    assert setting_keys.WARNING in " ".join(capsys.readouterr().out.split())
    step()
    assert (box / DROPIN).read_text(encoding="utf-8") == OPEN_TEXT
    assert cmd_config.cmd_config_set("security.private_only", "on") == 0
    assert "Warning" not in capsys.readouterr().out
    step()
    assert not (box / DROPIN).exists()


def test_config_set_refuses_off_while_enterprise_is_on(box, monkeypatch, capsys):
    monkeypatch.setattr(context, "_no_systemd", lambda: True)
    _enterprise(True)
    before = config.load()
    assert cmd_config.cmd_config_set("security.private_only", "off") == 2
    assert "while Enterprise is on" in " ".join(capsys.readouterr().err.split())
    assert config.load() == before


@pytest.mark.parametrize("value", [False, True])
def test_the_helper_saves_private_only_and_starts_one_apply(env, value):  # noqa: F811
    answer = _call(op="general", key="security.private_only", value=value)
    assert answer["ok"] and answer["applies"] is True
    assert config.load()["security"]["private_only"] is value and env == [True]


@pytest.mark.parametrize("group", [False, True])
def test_the_helper_refuses_off_while_enterprise_is_on(env, monkeypatch, group):  # noqa: F811
    monkeypatch.setattr(hostaddr, "enterprise_holds", lambda cfg: True)    # the module alone would close the store
    before = config.load()
    change = ({"values": {"security.private_only": False, "security.mdns": False}} if group
              else {"key": "security.private_only", "value": False})
    answer = _call(op="general_group" if group else "general", **change)
    assert answer["ok"] is False and answer["status"] == 400 and "while Enterprise is on" in answer["error"]
    assert config.load() == before and env == []


def _from(address: str) -> SimpleNamespace:
    """A status request of a port change, coming from `address`."""
    return SimpleNamespace(method="GET", scope={"scheme": "https", "path": "/setup/api/job", "query_string": b"job_id=j"},
                           headers=_Headers({"host": "hub.local:8710"}), client=SimpleNamespace(host=address))


class _Headers(dict):
    def getlist(self, name):
        return [self[name]] if name in self else []


def test_a_port_change_still_refuses_a_public_caller_while_the_hub_is_open(box):
    _save({"private_only": False})
    assert port_handoff._allowed(_from("192.0.2.20"), 8710, "j") is False      # not a home network either
    assert port_handoff._allowed(_from("192.168.1.20"), 8710, "j") is True
    assert port_handoff._allowed(_from(PUBLIC), 8710, "j") is False


def test_the_outgoing_note_is_left_out_only_while_the_hub_is_open(box, monkeypatch):
    assert hostaddr.reach_note(PUBLIC)
    _save({"private_only": False})
    assert hostaddr.reach_note(PUBLIC) is None
    _enterprise(True)
    assert hostaddr.reach_note(PUBLIC)
    _enterprise(False)

    def unread():
        raise OSError("unreadable")

    monkeypatch.setattr(config, "load", unread)
    assert hostaddr.reach_note(PUBLIC)

"""`security.mdns`: the network advert is written or removed by the apply job and by a port change; avahi-daemon
stays on, so `<hub>.local` goes on working."""
from __future__ import annotations

import subprocess

import pytest
from test_apply_exec import Recorder, _res
from test_hubport import _hub, states
from test_setup_page import CODE, env  # noqa: F401

from spoolwarden import apply, cli, config, hubport, helper as setup_helper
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

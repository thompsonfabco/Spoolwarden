"""RTA-X0362: a port change that fails part way puts the config, the drop-in and the advert back."""
import json
import subprocess

import pytest

from spoolwarden import apply, config, hostlayout, hubport, modules
from spoolwarden import moonraker_takeover as takeover
from spoolwarden.apply import executor as apply_executor, systemd_units

OLD_ADVERT = "<port>8710</port> old advert"      # what the advert file held before the change


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt", "bk", "root"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("SPOOLWARDEN_BACKUPS", str(tmp_path / "bk"))
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(tmp_path / "opt"))
    monkeypatch.setattr(apply_executor.shutil, "which", lambda name: None)       # no ufw note
    cfg = config.load()
    modules.native_settings(cfg)
    cfg["port"] = 8710
    cfg["modules"] = {n: n in ("server",) for n in modules.MODULES}
    config.save(cfg)
    res = tmp_path / "opt" / "resources" / "avahi"
    res.mkdir(parents=True)
    (res / "filament-kit.service").write_text("<port>8710</port>")
    advert = tmp_path / "root" / systemd_units.AVAHI_FILE.lstrip("/")
    advert.parent.mkdir(parents=True)
    advert.write_text(OLD_ADVERT)
    return tmp_path


def _states(port):
    return hubport.FREE


def test_x0362_a_restart_that_fails_puts_the_port_and_the_files_back(env):
    ran = []

    def run(cmd):
        ran.append(list(cmd))
        if cmd[:2] == ["systemctl", "restart"] and cmd[2] == hubport.HUB_UNIT and ran.count(cmd) == 1:
            raise subprocess.CalledProcessError(1, cmd)

    with pytest.raises(RuntimeError) as e:
        hubport.change_port("443", run=run, root=env / "root", state=_states)
    assert "not changed" in str(e.value)
    assert config.load()["port"] == 8710
    assert not (env / "root" / hubport.HUB_DROPIN.lstrip("/")).exists()
    assert (env / "root" / systemd_units.AVAHI_FILE.lstrip("/")).read_text() == OLD_ADVERT
    # the Hub is brought up again on the old port: daemon-reload, then a second restart
    assert ran.count(["systemctl", "restart", hubport.HUB_UNIT]) == 2


def test_x0362_a_failure_before_the_restart_leaves_nothing_changed(env):
    def run(cmd):
        if cmd[:2] == ["systemctl", "enable"]:
            raise subprocess.CalledProcessError(1, cmd)

    with pytest.raises(RuntimeError):
        hubport.change_port("443", run=run, root=env / "root", state=_states)
    assert config.load()["port"] == 8710
    assert not (env / "root" / hubport.HUB_DROPIN.lstrip("/")).exists()
    assert (env / "root" / systemd_units.AVAHI_FILE.lstrip("/")).read_text() == OLD_ADVERT


def test_x0362_a_good_change_still_goes_through(env):
    out = hubport.change_port("443", run=lambda c: None, root=env / "root", state=_states)
    assert config.load()["port"] == 443 and out[0] == "The Hub now uses port 443."


def test_x0362_a_module_error_from_the_station_refresh_puts_everything_back(env, monkeypatch):
    def refuse(cfg, **kw):
        raise modules.ModuleError("cannot resolve station.allow host")

    cfg = config.load()
    cfg["modules"] = {n: n in ("server", "station") for n in modules.MODULES}
    config.save(cfg)
    monkeypatch.setattr(apply, "refresh_station", refuse)
    ran = []
    with pytest.raises(RuntimeError) as e:
        hubport.change_port("443", run=lambda c: ran.append(list(c)), root=env / "root", state=_states)
    assert "not changed" in str(e.value) and "cannot resolve" in str(e.value)
    assert config.load()["port"] == 8710
    assert not (env / "root" / hubport.HUB_DROPIN.lstrip("/")).exists()
    assert (env / "root" / systemd_units.AVAHI_FILE.lstrip("/")).read_text() == OLD_ADVERT


def test_x0362_the_command_line_says_it_without_a_traceback(env, monkeypatch, capsys):
    from spoolwarden import address_cli, cli

    def refuse(text, **kw):
        raise modules.ModuleError("cannot resolve station.allow host")

    monkeypatch.setattr(cli, "_is_root", lambda: True)
    monkeypatch.setattr(hubport, "change_port", refuse)
    monkeypatch.setattr(hubport, "check_port", lambda *a, **k: (443, ""))
    assert address_cli.cmd_port("443", yes=True) == 1
    assert "could not be moved" in capsys.readouterr().err


@pytest.mark.parametrize("fails", [False, True], ids=["changed", "put back"])
def test_a_port_change_with_the_advert_off_rewrites_the_port_the_printer_port_page_reads(env, fails):
    config.save({**config.load(), "security": {"mdns": False}})
    policy = env / "root" / hostlayout.MOONRAKER_POLICY_FILE.lstrip("/")
    policy.parent.mkdir(parents=True, exist_ok=True)
    before = b'{"armed": true, "bind": "0.0.0.0", "clients": [], "hub_port": 8710}\n'
    policy.write_bytes(before)

    def run(cmd):
        if fails and cmd[:2] == ["systemctl", "restart"] and cmd[2] == hubport.HUB_UNIT:
            fails_once.append(1)
            if len(fails_once) == 1:
                raise subprocess.CalledProcessError(1, cmd)

    fails_once: list[int] = []
    if fails:
        with pytest.raises(RuntimeError):
            hubport.change_port("443", run=run, root=env / "root", state=_states)
        assert policy.read_bytes() == before
    else:
        hubport.change_port("443", run=run, root=env / "root", state=_states)
        assert json.loads(policy.read_bytes())["hub_port"] == 443


def _policy(env, data: bytes):
    """The printer port's policy file of a Hub with the network advert off, holding `data`."""
    config.save({**config.load(), "security": {"mdns": False}})
    policy = env / "root" / hostlayout.MOONRAKER_POLICY_FILE.lstrip("/")
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_bytes(data)
    return policy


@pytest.mark.parametrize("data", [b"", b'{"armed": tr', b"[]\n"], ids=["empty", "cut off", "not an object"])
def test_a_damaged_policy_file_does_not_stop_a_port_change(env, data):
    policy = _policy(env, data)
    hubport.change_port("443", run=lambda cmd: None, root=env / "root", state=_states)
    assert config.load()["port"] == 443 and policy.read_bytes() == data


def test_a_failed_port_change_puts_back_only_the_port_of_the_policy_file(env):
    policy = _policy(env, b'{"armed": true, "clients": ["192.168.50.7"], "hub_port": 8710}\n')
    failed: list[int] = []

    def run(cmd):
        if cmd == ["systemctl", "restart", hubport.HUB_UNIT] and not failed:
            failed.append(1)        # a printer is forgotten while the Hub restarts
            policy.write_bytes(b'{"armed": true, "clients": [], "hub_port": 443}\n')
            raise subprocess.CalledProcessError(1, cmd)

    with pytest.raises(RuntimeError):
        hubport.change_port("443", run=run, root=env / "root", state=_states)
    assert json.loads(policy.read_bytes()) == {"armed": True, "clients": [], "hub_port": 8710}


def test_a_port_change_keeps_what_was_written_to_the_policy_file_meanwhile(env):
    policy = _policy(env, b'{"armed": true, "clients": ["192.168.50.7"], "hub_port": 8710}\n')
    changed: list[int] = []

    def run(cmd):
        if "avahi-daemon" in " ".join(cmd) and not changed:
            changed.append(1)       # a printer is forgotten before the port's write
            policy.write_bytes(b'{"armed": true, "clients": [], "hub_port": 8710}\n')

    hubport.change_port("443", run=run, root=env / "root", state=_states)
    assert changed and json.loads(policy.read_bytes()) == {"armed": True, "clients": [], "hub_port": 443}


def test_the_listener_policy_names_the_port_saved_now_not_the_one_read_earlier(env, monkeypatch):
    config.save({**config.load(), "security": {"mdns": False}, "port": 8710})
    earlier = config.load()
    config.save({**config.load(), "port": 443})     # a port change after `enable` read the settings
    written: list[str] = []
    monkeypatch.setattr(takeover, "reader_keys", lambda cfg, policy: {})
    monkeypatch.setattr(takeover, "printer_edits", lambda cfg: False)
    monkeypatch.setattr(takeover, "_api_clients_to_write", lambda: None)
    monkeypatch.setattr(takeover, "_bring_up", lambda actions, armed, **kw: written.extend(
        a.arg[1] for a in [*actions, armed] if a.kind == "install_file" and a.arg[0] == str(takeover.POLICY)))
    takeover._apply_policy(earlier, takeover.Policy.parse({"bind": "0.0.0.0", "clients": ["192.168.50.7"]}))
    assert written and [json.loads(w)["hub_port"] for w in written] == [443] * len(written)

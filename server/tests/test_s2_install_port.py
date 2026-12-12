"""RTA-X0362: a port change that fails part way puts the config, the drop-in and the advert back."""
import subprocess

import pytest

from spoolwarden import config, hubport, modules
from spoolwarden.apply import executor as apply_executor

OLD_ADVERT = "<port>8710</port> old advert"      # what the advert file held before the change


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt", "bk", "root"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "bk"))
    monkeypatch.setenv("FK_OPT", str(tmp_path / "opt"))
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    monkeypatch.setattr(apply_executor.shutil, "which", lambda name: None)       # no ufw note
    cfg = config.load()
    modules.native_settings(cfg)
    cfg["port"] = 8710
    cfg["modules"] = {n: n in ("server", "spoolman") for n in modules.MODULES}
    config.save(cfg)
    res = tmp_path / "opt" / "resources" / "avahi"
    res.mkdir(parents=True)
    (res / "filament-kit.service").write_text("<port>8710</port>")
    advert = tmp_path / "root" / "etc/avahi/services/filament-kit.service"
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
    assert (env / "root" / "etc/avahi/services/filament-kit.service").read_text() == OLD_ADVERT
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
    assert (env / "root" / "etc/avahi/services/filament-kit.service").read_text() == OLD_ADVERT


def test_x0362_a_good_change_still_goes_through(env):
    out = hubport.change_port("443", run=lambda c: None, root=env / "root", state=_states)
    assert config.load()["port"] == 443 and out[0] == "The Hub now uses port 443."

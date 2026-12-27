"""The updater (module `updates`, `spoolwarden update`) against a local fake release server."""
from __future__ import annotations

import base64
import json
import os
import shutil
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from spoolwarden import apply, cli, config, hostlayout, modules, release, update_preflight, updates
from spoolwarden.profiles import statexml
from step_lines import sentences
from test_release import FakeRelease, make_tarball

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def key(monkeypatch):
    priv = ed25519.Ed25519PrivateKey.generate()
    raw = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setattr(release, "PUBKEY", base64.b64encode(raw).decode())
    return priv


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(tmp_path / "state" / "inventory.db"))
    (tmp_path / "state" / "inventory.db").touch()       # the store of the 0.8.0 Hub these tests update (`_cfg` names it)
    monkeypatch.setattr(update_preflight, "require_backup", lambda cfg, target: None)  # the update steps are tested here; the backup evidence has its own tests (test_backup_assurance.py)
    monkeypatch.setattr(updates, "current_version", lambda: "1.0.0")
    return tmp_path


class Servers:
    """Fake releases by version; `latest` picks which one /releases/latest answers."""

    def __init__(self, key):
        self.key, self.by_ver, self.latest = key, {}, None

    def add(self, version, **kw):
        self.by_ver[version] = FakeRelease(self.key, version, **kw)
        self.latest = version
        return self.by_ver[version]

    def fetcher(self):
        outer = self

        class F(release.Fetcher):
            def release(self, repo=release.REPO, version=None):
                fr = outer.by_ver.get(version or outer.latest)
                if fr is None:
                    raise release.ReleaseError("HTTP 404: no such release")
                return release.Fetcher(fr.api).release("o/r", version)

            def get(self, url, limit, accept="application/octet-stream"):
                return release.Fetcher("http://127.0.0.1").get(url, limit, accept)

            def save(self, url, dest, limit):
                return release.Fetcher("http://127.0.0.1").save(url, dest, limit)
        return F("http://127.0.0.1")

    def close(self):
        for fr in self.by_ver.values():
            fr.close()


@pytest.fixture
def srv(key):
    s = Servers(key)
    yield s
    s.close()


def _cfg(env, on=("server", "updates"), **extra):
    cfg = config.load()
    modules.native_settings(cfg)      # the settings a 0.8.0 Hub has: the built-in inventory
    cfg["modules"] = {n: n in on for n in modules.MODULES}
    cfg.update(extra)
    config.save(cfg)
    return config.load()


class Runner:
    """Records commands. `rc`: install.sh's exit code, or {version folder: exit code or an exception to raise
    or a callable to call}."""

    def __init__(self, rc=0):
        self.cmds, self.rc = [], rc
        self.installed = []

    def __call__(self, cmd):
        self.cmds.append(cmd)
        if cmd[0] == "bash":
            assert Path(cmd[1]).name == "install.sh" and Path(cmd[1]).is_file()
            folder = Path(cmd[1]).parent.name
            self.installed.append(folder)
            out = self.rc.get(folder, 0) if isinstance(self.rc, dict) else self.rc
            if isinstance(out, BaseException):
                raise out
            if callable(out):
                return out()
            return out
        return 0


def _state(env) -> dict:
    return statexml.read(env / "opt" / "releases" / "state.json")


# ---------------------------------------------------------------- registration

def test_updates_module_is_opt_in_with_its_timer():
    m = modules.MODULES["updates"]
    assert m.units == ("filament-kit-update.timer",) and m.depends == ()
    assert "updates" in modules.OPT_IN
    assert all("updates" not in members for members in modules.MODES.values())


def test_plan_installs_and_enables_the_timer_only_when_on():
    cfg = modules.set_mode(config._merge(config.DEFAULTS, {}), "server")
    acts = apply.plan(cfg)
    assert ("disable", "filament-kit-update.timer") in [(a.kind, a.arg) for a in acts]
    cfg["modules"]["updates"] = True
    acts = apply.plan(cfg)
    pairs = [(a.kind, a.arg) for a in acts]
    assert ("install_unit", "filament-kit-update.timer") in pairs
    assert ("install_unit", "filament-kit-update.service") in pairs
    assert ("enable", "filament-kit-update.timer") in pairs


def test_unit_files_ship():
    svc = (ROOT / "install/systemd/filament-kit-update.service").read_text(encoding="utf-8")
    assert "ExecStart=/opt/filament-kit/venv/bin/filament-kit update --scheduled" in svc
    assert "User=" not in svc            # root: it runs install.sh
    timer = (ROOT / "install/systemd/filament-kit-update.timer").read_text(encoding="utf-8")
    assert "OnCalendar=daily" in timer


def test_release_workflow_signs_sums_with_the_secret():
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    # the secret under its new name first, the old one while the owner has not entered the new one
    assert "FK_RELEASE_KEY: ${{ secrets.SPOOLWARDEN_RELEASE_KEY || secrets.FK_RELEASE_KEY }}" in text
    assert "python tools/sign_release.py sign dist/SHA256SUMS" in text
    for f in ("dist/get.sh", "dist/SHA256SUMS", "dist/SHA256SUMS.sig"):
        assert f in text
    assert "echo \"$FK_RELEASE_KEY" not in text and "set -x" not in text


# ---------------------------------------------------------------- check

def test_half_install_says_nothing_on_a_whole_install(env):
    (env / "opt" / "venv").mkdir()
    (env / "opt" / ".fk-installed").write_text("x\n")
    assert updates.half_install() is None


def test_half_install_says_nothing_with_no_program_here(env):
    assert updates.half_install() is None        # a checkout or a test


def test_half_install_names_the_line_and_the_version_to_go_back_to(env):
    (env / "opt" / "venv").mkdir()
    assert updates.half_install() == config.GET_COMMAND
    updates._write_state(previous="1.2.3")
    assert updates.half_install() == config.GET_COMMAND + " --version 1.2.3"
    updates._write_state(previous="1.2.3; rm -rf /")
    assert updates.half_install() == config.GET_COMMAND


def test_summary_carries_the_half_install_line(env):
    (env / "opt" / "venv").mkdir()
    assert updates.summary()["half_install"] == config.GET_COMMAND


def test_check_says_newer(env, srv, key, capsys):
    srv.add("1.1.0")
    assert updates.check(_cfg(env), fetcher=srv.fetcher()) == 0
    assert "Latest release: 1.1.0." in capsys.readouterr().out


def test_check_up_to_date(env, srv, key, capsys):
    srv.add("1.0.0")
    assert updates.check(_cfg(env), fetcher=srv.fetcher()) == 0
    assert "up to date" in capsys.readouterr().out


# ---------------------------------------------------------------- update

def test_update_installs_and_keeps_the_previous(env, srv, key, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    run = Runner()
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run, now=1000.0) == 0
    assert run.installed == ["spoolwarden-1.1.0"]
    st = _state(env)
    assert st["previous"] == "1.0.0" and st["held"] is None and st["last_ok_at"] == 1000.0
    kept = sorted(p.name for p in (env / "opt/releases").iterdir() if p.is_dir())
    assert kept == ["1.0.0", "1.1.0"]
    assert "Installed 1.1.0. The Hub is back." in capsys.readouterr().out


def test_update_stops_the_services_when_systemd(env, srv, key, monkeypatch):
    srv.add("1.0.0")
    srv.add("1.1.0")
    monkeypatch.delenv("FK_NO_SYSTEMD")
    monkeypatch.setattr(updates, "_require_root", lambda: True)
    run = Runner()
    assert updates.update(_cfg(env, on=("server", "web", "updates")), fetcher=srv.fetcher(),
                          run=run) == 0
    # timers and the setup page's helper socket first (M6: nothing starts an apply mid-update)
    assert run.cmds[0] == ["systemctl", "stop", "filament-kit-setup.socket", "filament-kit-update.timer"]
    assert run.cmds[1] == ["systemctl", "stop", "filament-kit.service",
                           "filament-kit-web.service"]
    assert run.cmds[2][0] == "bash" and len(run.cmds) == 3   # install.sh's modules apply starts them again


START = [["systemctl", "start", "filament-kit.service"],  # what a failed install starts again, in order
         ["systemctl", "start", "filament-kit-setup.socket", "filament-kit-build.path",
          "filament-kit-update.timer"]]


@pytest.fixture
def systemd(monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD")
    monkeypatch.setattr(updates, "_require_root", lambda: True)


def _on():
    return ("server", "presets", "updates")


def test_failed_install_without_a_kept_copy_starts_the_units_again(env, srv, key, systemd, capsys):
    srv.add("1.1.0")
    run = Runner(rc=3)
    assert updates.update(_cfg(env, on=_on()), fetcher=srv.fetcher(), run=run) == 1
    assert run.cmds[-2:] == START
    assert "previous" not in updates._read_state() and updates._read_state()["failed"] == "1.1.0"
    assert "--version 1.0.0" in capsys.readouterr().err


def test_install_failing_halfway_reinstalls_the_running_version(env, srv, key, systemd, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    updates._write_state(previous="0.9.0")
    run = Runner(rc={"spoolwarden-1.1.0": 7})
    assert updates.update(_cfg(env, on=_on()), fetcher=srv.fetcher(), run=run, now=50.0) == 1
    assert run.installed == ["spoolwarden-1.1.0", "spoolwarden-1.0.0"]
    # the failed attempt started the units again before the reinstall stopped them once more
    i = run.cmds.index(["bash", run.cmds[2][1]])
    assert run.cmds[i + 1:i + 3] == START
    st = updates._read_state()
    assert st["failed"] == "1.1.0" and st["previous"] == "0.9.0"      # 1.0.0 runs again: previous as it was
    assert "1.0.0 is back in place" in capsys.readouterr().err


def test_previous_is_recorded_before_the_install(env, srv, key):
    srv.add("1.0.0")
    srv.add("1.1.0")
    seen = []
    run = Runner(rc={"spoolwarden-1.1.0": lambda: seen.append(updates._read_state().get("previous")) or 0})
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 0
    assert seen == ["1.0.0"]


def test_update_from_an_old_named_release_and_rollback_to_it(env, srv, key, monkeypatch):
    """A release after 0.6.12 carries spoolwarden-<v>.tar.gz only; the running release's own copy may still be
    filament-kit-<v>.tar.gz. Both are kept, and the rollback installs the old-named one."""
    srv.add("1.0.0", brand="filament-kit", tarball=make_tarball("1.0.0", top="filament-kit-1.0.0"))
    srv.add("1.1.0")
    assert sorted(srv.by_ver["1.1.0"].files) == ["SHA256SUMS", "SHA256SUMS.sig", "spoolwarden-1.1.0.tar.gz"]
    cfg = _cfg(env)
    run = Runner()
    assert updates.update(cfg, fetcher=srv.fetcher(), run=run) == 0
    assert run.installed == ["spoolwarden-1.1.0"]
    store = env / "opt" / "releases"
    assert sorted(os.listdir(store / "1.1.0")) == ["SHA256SUMS", "SHA256SUMS.sig", "spoolwarden-1.1.0.tar.gz"]
    assert sorted(os.listdir(store / "1.0.0")) == ["SHA256SUMS", "SHA256SUMS.sig", "filament-kit-1.0.0.tar.gz"]
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    run = Runner()
    assert updates.rollback(cfg, run=run) == 0
    assert run.installed == ["filament-kit-1.0.0"]


def test_both_failing_keeps_previous_and_says_how_to_roll_back(env, srv, key, systemd, monkeypatch, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    cfg = _cfg(env, on=_on())
    run = Runner(rc=9)
    assert updates.update(cfg, fetcher=srv.fetcher(), run=run) == 1
    assert run.installed == ["spoolwarden-1.1.0", "spoolwarden-1.0.0"]
    assert run.cmds[-2:] == START
    assert updates._read_state()["previous"] == "1.0.0"
    assert "sudo spoolwarden update --rollback" in capsys.readouterr().err
    # the rollback afterwards works (this process may still report the old version after a half-done install)
    run = Runner()
    assert updates.rollback(cfg, run=run) == 0
    assert run.installed == ["spoolwarden-1.0.0"]


def test_failed_version_is_not_retried_daily(env, srv, key):
    srv.add("1.0.0")
    srv.add("1.1.0")
    cfg = _cfg(env)
    run = Runner(rc={"spoolwarden-1.1.0": 1})
    assert updates.update(cfg, scheduled=True, fetcher=srv.fetcher(), run=run, now=0.0) == 1
    run = Runner()
    for day in (1, 2, 3):
        assert updates.update(cfg, scheduled=True, fetcher=srv.fetcher(), run=run, now=day * 86400.0) == 0
    assert run.cmds == []
    # a newer release is tried, and clears the mark
    srv.add("1.2.0")
    assert updates.update(cfg, scheduled=True, fetcher=srv.fetcher(), run=run, now=4 * 86400.0) == 0
    assert run.installed == ["spoolwarden-1.2.0"] and updates._read_state()["failed"] is None


def test_manual_update_retries_a_failed_version(env, srv, key):
    srv.add("1.0.0")
    srv.add("1.1.0")
    cfg = _cfg(env)
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner(rc={"spoolwarden-1.1.0": 1})) == 1
    run = Runner()
    assert updates.update(cfg, fetcher=srv.fetcher(), run=run) == 0
    assert run.installed == ["spoolwarden-1.1.0"] and updates._read_state()["failed"] is None


def test_run_raising_oserror_starts_the_units_again(env, srv, key, systemd):
    srv.add("1.1.0")
    run = Runner(rc=OSError("bash missing"))
    assert updates.update(_cfg(env, on=_on()), fetcher=srv.fetcher(), run=run) == 1
    assert run.cmds[-2:] == START


def test_unexpected_exception_still_starts_the_units_again(env, srv, key, systemd):
    srv.add("1.1.0")
    run = Runner(rc=RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        updates.update(_cfg(env, on=_on()), fetcher=srv.fetcher(), run=run)
    assert run.cmds[-2:] == START


def test_sigterm_during_install_starts_the_units_again(env, srv, key, systemd):
    import signal
    srv.add("1.1.0")
    before = signal.getsignal(signal.SIGTERM)

    def term():                         # what the kernel does: call the handler the updater installed
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler) and handler is not before
        handler(signal.SIGTERM, None)
        return 0
    run = Runner(rc=term)
    with pytest.raises(SystemExit) as e:
        updates.update(_cfg(env, on=_on()), fetcher=srv.fetcher(), run=run)
    assert e.value.code == 128 + signal.SIGTERM
    assert run.cmds[-2:] == START
    assert signal.getsignal(signal.SIGTERM) is before       # handler restored
    assert not (env / "opt/releases/.work").exists()


@pytest.mark.skipif(os.name != "posix", reason="a real SIGTERM to this process")
def test_real_sigterm_during_install(env, srv, key, systemd):
    import signal
    srv.add("1.1.0")
    run = Runner(rc=lambda: os.kill(os.getpid(), signal.SIGTERM) or 0)
    with pytest.raises(SystemExit):
        updates.update(_cfg(env, on=_on()), fetcher=srv.fetcher(), run=run)
    assert run.cmds[-2:] == START


def test_update_unit_starts_the_kit_when_the_run_did_not_succeed():
    svc = (ROOT / "install/systemd/filament-kit-update.service").read_text(encoding="utf-8")
    line = next(ln for ln in svc.splitlines() if ln.startswith("ExecStopPost="))
    assert '"$$SERVICE_RESULT" != success' in line and "--state=enabled" in line
    assert "systemctl start --no-block \"$$unit\"" in line and "/opt/filament-kit/venv" not in line


@pytest.mark.skipif(not hasattr(__import__("signal"), "SIGHUP"), reason="no SIGHUP on Windows")
def test_sighup_during_install_starts_the_units_again(env, srv, key, systemd):
    import signal
    srv.add("1.1.0")
    before = signal.getsignal(signal.SIGHUP)
    run = Runner(rc=lambda: os.kill(os.getpid(), signal.SIGHUP) or 0)
    with pytest.raises(SystemExit) as e:
        updates.update(_cfg(env, on=_on()), fetcher=srv.fetcher(), run=run)
    assert e.value.code == 128 + signal.SIGHUP
    assert run.cmds[-2:] == START and signal.getsignal(signal.SIGHUP) is before


def _term():
    import signal
    signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    return 0


@pytest.mark.parametrize("kill", ["sigterm", "exception"])
def test_killed_install_is_marked_failed_and_not_retried_by_the_timer(env, srv, key, kill):
    srv.add("1.0.0")
    srv.add("1.1.0")
    cfg = _cfg(env)
    run = Runner(rc={"spoolwarden-1.1.0": _term if kill == "sigterm" else RuntimeError("boom")})
    with pytest.raises(SystemExit if kill == "sigterm" else RuntimeError):
        updates.update(cfg, scheduled=True, fetcher=srv.fetcher(), run=run, now=100.0)
    st = updates._read_state()
    assert st["failed"] == "1.1.0" and st["last_ok_at"] == 100.0 and st["previous"] == "1.0.0"
    run = Runner()
    assert updates.update(cfg, scheduled=True, fetcher=srv.fetcher(), run=run, now=100.0 + 86400) == 0
    assert run.cmds == []
    assert updates.rollback(cfg, run=run) == 0 and run.installed == ["spoolwarden-1.0.0"]


def test_refused_unpack_keeps_previous_as_it_was(env, srv, key, systemd, monkeypatch, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    updates._write_state(previous="0.9.0")

    def refuse(tarball, version, dest):
        raise release.ReleaseError("the tarball holds an unexpected entry 'x'; nothing was installed")
    monkeypatch.setattr(release, "extract", refuse)
    run = Runner()
    assert updates.update(_cfg(env, on=_on()), fetcher=srv.fetcher(), run=run) == 1
    assert run.cmds == []                                   # nothing stopped, nothing run
    assert updates._read_state()["previous"] == "0.9.0"
    assert "unexpected entry" in capsys.readouterr().err


def test_up_to_date_does_nothing(env, srv, key):
    srv.add("1.0.0")
    run = Runner()
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run, now=5.0) == 0
    assert run.cmds == [] and _state(env)["last_ok_at"] == 5.0


@pytest.mark.parametrize("tamper", ["tamper_sig", "tamper_tar"])
def test_tampered_release_installs_nothing(env, srv, key, tamper, capsys):
    srv.add("1.1.0", **{tamper: True})
    run = Runner()
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 1
    assert run.cmds == []
    assert not (env / "opt/releases/1.1.0").exists()
    assert "nothing was installed" in capsys.readouterr().err


def test_no_rollback_copy_still_updates_with_a_warning(env, srv, key, capsys):
    srv.add("1.1.0")                     # the installed 1.0.0 is not on the server
    run = Runner()
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 0
    out, err = capsys.readouterr()
    assert "no verified copy of the installed 1.0.0" in err and "No rollback copy is kept." in out
    assert _state(env)["previous"] is None


def test_scheduled_needs_the_module_and_a_due_check(env, srv, key, capsys):
    srv.add("1.1.0")
    run = Runner()
    assert updates.update(_cfg(env, on=("server",)), scheduled=True, fetcher=srv.fetcher(),
                          run=run) == 0
    assert "module is off" in capsys.readouterr().out and run.cmds == []
    updates._write_state(last_ok_at=1000.0)
    cfg = _cfg(env)
    assert updates.update(cfg, scheduled=True, fetcher=srv.fetcher(), run=run, now=1000.0 + 3600) == 0
    assert "not due" in capsys.readouterr().out and run.cmds == []
    assert updates.update(cfg, scheduled=True, fetcher=srv.fetcher(), run=run, now=1000.0 + 21 * 3600) == 0
    assert run.installed == ["spoolwarden-1.1.0"]


def test_weekly_schedule(env, srv, key):
    updates._write_state(last_ok_at=0.0)
    cfg = _cfg(env, updates={"schedule": "weekly"})
    assert not updates.due(cfg, 2 * 86400) and updates.due(cfg, 7 * 86400)
    with pytest.raises(release.ReleaseError):
        updates.settings({"updates": {"schedule": "hourly"}})


def test_not_installed_refuses(env, srv, key, capsys):
    assert updates.update(config.load(), fetcher=srv.fetcher(), run=Runner()) == 1
    assert "not installed" in capsys.readouterr().err


@pytest.mark.skipif(updates.fcntl is None, reason="flock: Linux only")
def test_busy_printer_skips(env, srv, key, capsys):
    import fcntl
    srv.add("1.1.0")
    d = env / "state" / "printers" / "SERIAL1"
    d.mkdir(parents=True)
    with open(d / "mapping.lock", "a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_SH)         # a load's write phase
        run = Runner()
        assert updates.update(_cfg(env), scheduled=True, fetcher=srv.fetcher(), run=run) == 0
        assert run.cmds == [] and "SERIAL1 is mapping or loading" in capsys.readouterr().out
        assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 1
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 0


def test_busy_printer_refuses_via_the_guard(env, srv, key, monkeypatch, capsys):
    """Platform-independent: whatever printers_idle raises Busy for stops the install."""
    srv.add("1.1.0")

    def busy():
        raise updates.Busy("SERIAL2")
    monkeypatch.setattr(updates, "printers_idle", busy)
    run = Runner()
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 1
    assert run.cmds == [] and "SERIAL2" in capsys.readouterr().err


# ---------------------------------------------------------------- rollback

def test_rollback_reinstalls_the_previous_and_holds_the_newer(env, srv, key, monkeypatch, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    cfg = _cfg(env)
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner()) == 0
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    run = Runner()
    assert updates.rollback(cfg, run=run) == 0
    assert run.installed == ["spoolwarden-1.0.0"]
    assert _state(env)["held"] == "1.1.0" and _state(env)["previous"] is None
    # the timer leaves the rolled-back version alone; by hand it installs
    monkeypatch.setattr(updates, "current_version", lambda: "1.0.0")
    updates._write_state(last_ok_at=0.0)
    run = Runner()
    assert updates.update(cfg, scheduled=True, fetcher=srv.fetcher(), run=run, now=10 ** 6) == 0
    assert run.cmds == [] and "rolled back" in capsys.readouterr().out
    assert updates.update(cfg, fetcher=srv.fetcher(), run=run) == 0
    assert run.installed == ["spoolwarden-1.1.0"] and _state(env)["held"] is None


def test_rollback_refuses_retained_076_after_same_port_moonraker_cutover(env, srv, monkeypatch, capsys):
    from spoolwarden.inventory_backends import NATIVE_URL

    srv.add("0.7.6")
    updates._download(srv.fetcher(), "o/r", "0.7.6")
    updates._write_state(previous="0.7.6")
    db = env / "state" / "inventory.db"
    db.touch()
    monkeypatch.setenv("FK_NATIVE_INVENTORY_DB", str(db))
    cfg = _cfg(env, on=("server", "updates", "inventory"), inventory_backend="native", spoolman_url=NATIVE_URL,
               native_moonraker={"bind": "127.0.0.1", "clients": ["127.0.0.1"]})

    assert "Moonraker compatibility listener" in updates.job_refusal("rollback", verified="0.7.6")
    run = Runner()
    assert updates.rollback(cfg, run=run) == 1
    assert "Moonraker compatibility listener" in capsys.readouterr().err
    assert run.cmds == []
    assert _state(env)["previous"] == "0.7.6"


def _native_hub(env, monkeypatch):
    """A Hub on the built-in inventory with a kept 0.7.7 as its rollback target."""
    from spoolwarden.inventory_backends import NATIVE_URL

    db = env / "state" / "inventory.db"
    db.touch()
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(db))
    return _cfg(env, on=("server", "updates", "inventory"), inventory_backend="native", spoolman_url=NATIVE_URL)


def test_rollback_refuses_a_0_7_target_over_the_inventory_the_update_to_0_8_moved(env, srv, monkeypatch, capsys):
    """R-A1 (b), RR-A1: the update's own record is the mark; the command, the console's check and the Updates view refuse."""
    srv.add("0.7.7")
    updates._download(srv.fetcher(), "o/r", "0.7.7")
    updates._write_state(previous="0.7.7", **{updates.MIGRATED: "0.7.7"})
    cfg = _native_hub(env, monkeypatch)
    run = Runner()
    assert updates.rollback(cfg, run=run) == 1
    assert "going-back-to-spoolman.md" in capsys.readouterr().err and run.cmds == []
    assert "going-back-to-spoolman.md" in updates.job_refusal("rollback", verified="0.7.7")
    assert _state(env)["previous"] == "0.7.7"


def test_the_guard_is_the_shared_older_install_check(env, srv, monkeypatch):
    """RR-A2: rollback(), job_refusal and a nightly's way back all end in update_preflight.site(older=True), so the guard
    holds in `site` itself, and `admission` (every install of an older version) raises it."""
    from spoolwarden import release, update_preflight

    updates._write_state(**{updates.MIGRATED: "0.7.7"})
    cfg = _native_hub(env, monkeypatch)
    assert "going-back-to-spoolman.md" in update_preflight.site(cfg, older=True, target="0.7.7", live=False)
    assert update_preflight.site(cfg, older=True, target="0.8.0", live=False) is None        # 0.8 can read it
    assert update_preflight.site(cfg, live=False) is None                                      # an update is not a downgrade
    srv.add("0.7.7")
    updates._download(srv.fetcher(), "o/r", "0.7.7")
    with pytest.raises(release.ReleaseError, match="going-back-to-spoolman.md"):
        with update_preflight.admission(cfg, "0.7.7", older=True):
            pytest.fail("admitted")


def test_a_nightly_cannot_go_back_to_a_0_7_release_over_the_moved_inventory(env, srv, monkeypatch, capsys):
    """RR-A2: the nightly kit's way back to the latest signed release is a downgrade like any other."""
    srv.add("0.7.7")
    updates._write_state(**{updates.MIGRATED: "0.7.7"})
    cfg = _native_hub(env, monkeypatch)
    monkeypatch.setattr(updates, "current_version", lambda: "0.8.1")
    monkeypatch.setattr(updates, "version_text", lambda: "0.8.1-nightly.20261110")
    run = Runner()
    assert updates.update(cfg, fetcher=srv.fetcher(), run=run) != 0
    assert run.installed == [] and "going-back-to-spoolman.md" in capsys.readouterr().err


def test_a_console_import_report_does_not_stop_a_rollback_on_a_hub_native_since_0_7(env, srv, monkeypatch):
    """RR-A1: the report of a console import is not the update's record: no mark, so a 0.7.x target stays allowed."""
    from spoolwarden import inventory_migration

    srv.add("0.7.7")
    updates._download(srv.fetcher(), "o/r", "0.7.7")
    updates._write_state(previous="0.7.7")
    cfg = _native_hub(env, monkeypatch)
    (env / "state" / inventory_migration.REPORT_NAME).write_bytes(b"<report/>")
    assert updates.job_refusal("rollback", verified="0.7.7") is None
    run = Runner()
    assert updates.rollback(cfg, run=run) == 0 and run.installed == ["spoolwarden-0.7.7"]


def test_rollback_to_0_7_x_still_works_on_a_hub_that_was_native_before_0_8(env, srv, monkeypatch):
    """R-A2 / V9: no report of the update, so a legitimate 0.7.x `previous` is a way back."""
    srv.add("0.7.7")
    updates._download(srv.fetcher(), "o/r", "0.7.7")
    updates._write_state(previous="0.7.7")
    cfg = _native_hub(env, monkeypatch)
    assert updates.job_refusal("rollback", verified="0.7.7") is None
    run = Runner()
    assert updates.rollback(cfg, run=run) == 0 and run.installed == ["spoolwarden-0.7.7"]


def test_rollback_without_a_kept_version(env, key, capsys):
    assert updates.rollback(_cfg(env), run=Runner()) == 1
    assert "nothing to roll back to" in capsys.readouterr().err


def test_rollback_refuses_a_changed_copy(env, srv, key, monkeypatch, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    cfg = _cfg(env)
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner()) == 0
    tar = env / "opt/releases/1.0.0/spoolwarden-1.0.0.tar.gz"
    tar.write_bytes(tar.read_bytes() + b"x")
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    run = Runner()
    assert updates.rollback(cfg, run=run) == 1 and run.cmds == []


# ---------------------------------------------------------------- cli

def test_cli_update_check(env, srv, key, monkeypatch, capsys):
    srv.add("1.2.0")
    _cfg(env)
    monkeypatch.setattr(updates, "default_fetcher", lambda cfg: srv.fetcher())
    assert cli.main(["update", "--check"]) == 0
    assert "Latest release: 1.2.0." in capsys.readouterr().out


def test_cli_update_flags_are_exclusive(capsys):
    with pytest.raises(SystemExit):
        cli.main(["update", "--check", "--rollback"])


@pytest.mark.skipif(os.name != "posix", reason="runs the release's install.sh with bash")
def test_update_runs_the_real_install_sh(env, srv, key, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    assert updates.update(_cfg(env), fetcher=srv.fetcher()) == 0      # default_run: bash install.sh
    out = capsys.readouterr().out
    assert "installed" in out or "Installed 1.1.0. The Hub is back." in out
    assert not (env / "opt/releases/.work").exists()


# ---------------------------------------------------------------- units the version being left introduced

def _ship(env, *units):
    """What install.sh leaves in resources/systemd: exactly these unit files."""
    d = env / "opt" / "resources" / "systemd"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    for u in units:
        (d / u).write_text("[Unit]\n")


def _ships_then(env, rc, *units):
    def install():
        _ship(env, *units)
        return rc
    return install


NEWER_UNITS = ("filament-kit.service", "filament-kit-new.timer", "filament-kit-new.service", "filament-kit-job@.service")


@pytest.fixture
def unit_dir(env, monkeypatch):
    d = env / "units"
    d.mkdir()
    monkeypatch.setattr(updates, "UNIT_DIR", str(d))
    for u in NEWER_UNITS:
        (d / u).write_text("[Unit]\n")
    return d


def _updated_to_1_1_0(env, srv, monkeypatch):
    srv.add("1.0.0")
    srv.add("1.1.0")
    cfg = _cfg(env)
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner()) == 0
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    _ship(env, *NEWER_UNITS)
    return cfg


def test_going_back_closes_the_hub_before_the_older_install_starts(env, srv, key, systemd, unit_dir, monkeypatch):
    """`security.private_only` off: 0.8.2 does not know the drop-in, so it goes before that version does."""
    cfg = _updated_to_1_1_0(env, srv, monkeypatch)
    folder = unit_dir / f"{hostlayout.HUB_UNIT}.d"
    folder.mkdir()
    (folder / "15-any-address.conf").write_text("[Service]\nIPAddressAllow=any\n")
    (folder / "override.conf").write_text("[Service]\n")
    cfg["security"] = {"private_only": False}
    config.save(cfg)
    seen = []
    run = Runner({"spoolwarden-1.0.0": lambda: seen.append(sorted(p.name for p in folder.iterdir())) or 0})
    assert updates.rollback(cfg, run=run) == 0
    assert seen == [["override.conf"]]
    assert config.load()["security"]["private_only"] is False      # the owner's choice stays


def test_going_back_installs_nothing_when_the_hub_cannot_be_closed(env, srv, key, systemd, unit_dir, monkeypatch, capsys):
    cfg = _updated_to_1_1_0(env, srv, monkeypatch)
    (unit_dir / f"{hostlayout.HUB_UNIT}.d" / "15-any-address.conf").mkdir(parents=True)      # cannot be unlinked
    run = Runner()
    assert updates.rollback(cfg, run=run) == 1
    assert run.installed == [] and "15-any-address.conf" in capsys.readouterr().err


def test_rollback_removes_the_units_only_the_newer_version_ships(env, srv, key, systemd, unit_dir, monkeypatch, capsys):
    cfg = _updated_to_1_1_0(env, srv, monkeypatch)
    (unit_dir / "someone-elses.service").write_text("[Unit]\n")
    run = Runner({"spoolwarden-1.0.0": _ships_then(env, 0, "filament-kit.service")})
    assert updates.rollback(cfg, run=run) == 0
    assert sorted(p.name for p in unit_dir.iterdir()) == ["filament-kit.service", "someone-elses.service"]
    assert ["systemctl", "disable", "--now", "filament-kit-new.timer"] in run.cmds
    assert ["systemctl", "disable", "--now", "filament-kit-new.service"] in run.cmds
    assert run.cmds.count(["systemctl", "daemon-reload"]) == 1
    assert "filament-kit-job@.service" in capsys.readouterr().out


def test_rollback_never_stops_a_template_it_may_be_running_in(env, srv, key, systemd, unit_dir, monkeypatch):
    """The setup page's rollback runs inside filament-kit-setup-job@rollback.service: its file goes, it runs on."""
    cfg = _updated_to_1_1_0(env, srv, monkeypatch)
    run = Runner({"spoolwarden-1.0.0": _ships_then(env, 0, "filament-kit.service")})
    assert updates.rollback(cfg, run=run) == 0
    assert ["systemctl", "disable", "filament-kit-job@.service"] in run.cmds
    assert ["systemctl", "disable", "--now", "filament-kit-job@.service"] not in run.cmds
    assert not [c for c in run.cmds if c[:2] == ["systemctl", "stop"] and any("job@" in w for w in c)]
    assert not (unit_dir / "filament-kit-job@.service").exists()


def test_failed_rollback_removes_no_unit(env, srv, key, systemd, unit_dir, monkeypatch):
    cfg = _updated_to_1_1_0(env, srv, monkeypatch)
    run = Runner({"spoolwarden-1.0.0": _ships_then(env, 1, "filament-kit.service")})
    assert updates.rollback(cfg, run=run) == 1
    assert (unit_dir / "filament-kit-new.timer").exists() and (unit_dir / "filament-kit-job@.service").exists()


def test_rollback_with_the_same_units_reloads_nothing(env, srv, key, systemd, unit_dir, monkeypatch):
    cfg = _updated_to_1_1_0(env, srv, monkeypatch)
    run = Runner({"spoolwarden-1.0.0": _ships_then(env, 0, *NEWER_UNITS)})
    assert updates.rollback(cfg, run=run) == 0
    assert ["systemctl", "daemon-reload"] not in run.cmds
    assert (unit_dir / "filament-kit-new.timer").exists()


def test_rollback_leaving_no_unit_list_removes_nothing(env, srv, key, systemd, unit_dir, monkeypatch):
    """An install that succeeded but left no resources/systemd says nothing about what the older version ships."""
    cfg = _updated_to_1_1_0(env, srv, monkeypatch)

    def install():
        shutil.rmtree(env / "opt" / "resources")
        return 0
    assert updates.rollback(cfg, run=Runner({"spoolwarden-1.0.0": install})) == 0
    assert (unit_dir / "filament-kit-new.timer").exists()


def test_a_unit_that_cannot_be_removed_only_warns(env, srv, key, systemd, unit_dir, monkeypatch, capsys):
    cfg = _updated_to_1_1_0(env, srv, monkeypatch)
    real = Path.unlink

    def unlink(self, *a, **kw):
        if self.name == "filament-kit-new.timer":
            raise PermissionError("read-only")
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, "unlink", unlink)
    run = Runner({"spoolwarden-1.0.0": _ships_then(env, 0, "filament-kit.service")})
    assert updates.rollback(cfg, run=run) == 0
    err = capsys.readouterr().err
    assert "filament-kit-new.timer" in err and "warning" in err
    assert not (unit_dir / "filament-kit-new.service").exists()


def test_failed_update_put_back_removes_what_the_failed_version_added(env, srv, key, systemd, unit_dir):
    srv.add("1.0.0")
    srv.add("1.1.0")
    _ship(env, "filament-kit.service")
    run = Runner({"spoolwarden-1.1.0": _ships_then(env, 1, "filament-kit.service", "filament-kit-new.timer"),
                  "spoolwarden-1.0.0": _ships_then(env, 0, "filament-kit.service")})
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 1
    assert run.installed == ["spoolwarden-1.1.0", "spoolwarden-1.0.0"]
    assert not (unit_dir / "filament-kit-new.timer").exists()
    assert (unit_dir / "filament-kit.service").exists()


def test_an_update_removes_no_unit(env, srv, key, systemd, unit_dir):
    srv.add("1.0.0")
    srv.add("1.1.0")
    _ship(env, "filament-kit.service", "filament-kit-new.timer")
    run = Runner({"spoolwarden-1.1.0": _ships_then(env, 0, "filament-kit.service")})
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 0
    assert (unit_dir / "filament-kit-new.timer").exists()


def test_no_systemd_touches_no_unit_file(env, srv, key, unit_dir, monkeypatch):
    cfg = _updated_to_1_1_0(env, srv, monkeypatch)
    run = Runner({"spoolwarden-1.0.0": _ships_then(env, 0, "filament-kit.service")})
    assert updates.rollback(cfg, run=run) == 0
    assert (unit_dir / "filament-kit-new.timer").exists()


# ---------------------------------------------------------------- the job's step lines (the design, components 8.4)

def test_an_update_writes_its_three_steps_with_the_version_it_installs(env, srv, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=Runner()) == 0
    assert sentences(capsys.readouterr().out, 3) == ["Downloading 1.1.0", "Checking its signature", "Installing"]


def test_an_update_that_finds_nothing_new_writes_no_step_lines(env, srv, capsys):
    srv.add("1.0.0")
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=Runner()) == 0
    assert "==> step" not in capsys.readouterr().out


def test_the_installing_step_starts_after_the_check_and_before_the_first_command(env, srv, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    seen = []

    def run(cmd):
        seen.append(capsys.readouterr().out.count("==> step"))     # the step lines written when this command starts
        return 0
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 0
    assert seen[0] == 3         # downloading, checking and installing are all announced before install.sh runs


def test_a_rollback_writes_its_two_steps(env, srv, monkeypatch, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    cfg = _cfg(env)
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner()) == 0
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    capsys.readouterr()
    from spoolwarden import steps
    monkeypatch.setattr(steps, "_made_here", False)     # the rollback is a job of its own (a new process on a Hub)
    assert updates.rollback(cfg, run=Runner()) == 0
    assert sentences(capsys.readouterr().out, 2) == ["Finding the kept version", "Installing 1.0.0"]


def test_real_update_dispatches_stored_event_to_configured_webhook(env, srv, key, monkeypatch):
    import json
    from spoolwarden import events, webhook_transport, webhooks
    monkeypatch.setattr(webhook_transport, "approve", lambda *_: None)
    webhooks.configure({"url": "https://hooks.example.test/delivery", "kinds": ["hub.updated"]})
    deliveries = []
    monkeypatch.setattr(webhook_transport, "deliver", lambda url, private, body, headers: deliveries.append(json.loads(body)) or True)
    for version in ("1.0.0", "1.1.0"):
        srv.add(version)
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=Runner(), now=1000.0) == 0
    assert webhooks.pump_one()
    assert len(deliveries) == 1 and deliveries[0]["kind"] == "hub.updated"
    persisted = events.get(deliveries[0]["event_id"])
    assert persisted["data"] == {"from": "1.0.0", "to": "1.1.0", "rollback": "false"}
    assert not webhooks.pump_one()


# ---------------------------------------------------------------- a saved rule whose action the older release lacks

def _rules(env):
    cfg = _cfg(env)
    cfg["operational_rules"] = [{"key": key, "trigger": "print.failed", "action": "hub.send_alert", "enabled": True,
                                 "arguments": {"message": "Look", "severity": "bad"}} for key in ("night", "day")]
    config.save(cfg)
    return config.load()


def test_a_rule_alert_is_known_from_0_8_90(env):
    _rules(env)
    assert updates._rules_unfit("0.8.90") is None
    assert "night, day" in updates._rules_unfit("0.8.2")


def test_rollback_and_its_pre_check_refuse_over_a_rule_the_target_lacks(env, srv, key, monkeypatch, capsys):
    srv.add("1.0.0")
    srv.add("1.1.0")
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=Runner()) == 0
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    monkeypatch.setattr(updates, "RULE_ALERT_SINCE", "1.1.0")
    cfg = _rules(env)
    before = config.load()
    refused = updates.job_refusal("rollback", verified="1.0.0")
    assert "night, day" in refused and "config set operational_rules" in refused
    run = Runner()
    capsys.readouterr()
    assert updates.rollback(cfg, run=run) == 1
    assert run.cmds == [] and "night, day" in capsys.readouterr().err and config.load() == before
    cfg["operational_rules"] = []
    config.save(cfg)
    assert updates.job_refusal("rollback", verified="1.0.0") is None
    assert updates.rollback(config.load(), run=run) == 0 and run.installed == ["spoolwarden-1.0.0"]


def test_a_nightly_does_not_go_back_over_a_rule_the_release_lacks(env, srv, monkeypatch, capsys):
    srv.add("1.0.0")
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    monkeypatch.setattr(updates, "version_text", lambda: "1.1.0-nightly.20261110")
    monkeypatch.setattr(updates, "RULE_ALERT_SINCE", "1.1.0")
    run = Runner()
    assert updates.update(_rules(env), fetcher=srv.fetcher(), run=run) == 1
    assert run.installed == [] and "night, day" in capsys.readouterr().err


def test_the_pre_check_does_not_offer_a_nightly_a_way_back_over_a_rule(env, srv, monkeypatch):
    srv.add("1.0.0")
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    monkeypatch.setattr(updates, "version_text", lambda: "1.1.0-nightly.20261110")
    monkeypatch.setattr(updates, "RULE_ALERT_SINCE", "1.1.0")
    cfg = _rules(env)
    updates.check_info(cfg, fetcher=srv.fetcher())
    assert "night, day" in updates.job_refusal("update")
    cfg["operational_rules"] = []
    config.save(cfg)
    assert updates.job_refusal("update") is None

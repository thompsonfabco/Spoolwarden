"""No settings are lost around the swap of the settings folder, and by the savers F102 left (a restore, the installer,
the port, an old settings file, the menu's undo); an old SIEM card is told so."""
from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from types import SimpleNamespace

import pytest

from spoolwarden import backup, backup_io, config, hubport, locks, modules, safe_fs
from spoolwarden.cli import config_menu, context
from spoolwarden.enterprise import policy, siem, users
from spoolwarden.helper import server as helper_server
from spoolwarden.setup_console.enterprise import routes_audit_siem
from test_backup import ROOT, Runner, kit  # noqa: F401  (fixture)
from test_w01_savers import _Ui, _at, _port, _race

posix = pytest.mark.skipif(not hasattr(os, "fork"), reason="flock and two processes by fork")   # cases that need flock and fork


@pytest.fixture
def hub():
    """A Hub as installed, with the settings in files."""
    cfg = config.load()
    modules.native_settings(cfg)
    config.save(cfg)


def _free() -> bool:
    """Whether another process gets the settings' lock now."""
    child = os.fork()
    if child == 0:
        code = 2
        try:
            config._SAVE_LOCKS.clear()      # this process's own lock object, not the parent's held one
            code = 0 if config.editing().acquire(blocking=False) else 1
        finally:
            os._exit(code)
    code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    assert code in (0, 1)
    return code == 0


@posix
def test_a_lock_waited_for_across_a_folder_swap_is_taken_on_the_new_file(tmp_path):
    folder = tmp_path / "etc"
    folder.mkdir()
    first, waiter = (locks.ProcessLock(folder / "x.lock") for _ in range(2))
    got, done = threading.Event(), threading.Event()

    def wait() -> None:
        with waiter:
            got.set()
            done.wait(30)

    first.acquire()
    thread = threading.Thread(target=wait)
    thread.start()
    time.sleep(0.5)                     # the waiter is in flock on the old file
    folder.rename(tmp_path / "etc.old")
    folder.mkdir()
    first.release()
    try:
        assert got.wait(30)
        assert locks.ProcessLock(folder / "x.lock").acquire(blocking=False) is False, "two holders of one lock"
    finally:
        done.set()
        thread.join(30)


@posix
def test_a_restore_holds_the_settings_from_before_the_swap_until_after_it(kit, monkeypatch):
    archive = backup.create()
    seen: list[bool] = []
    real = backup_io._RestoreSlot.publish

    def publish(slot):
        if slot.path != config.paths().etc:
            return real(slot)
        seen.append(_free())
        real(slot)
        seen.append(_free())

    monkeypatch.setattr(backup_io._RestoreSlot, "publish", publish)
    at_apply: list[bool] = []

    class Probe(Runner):
        def __call__(self, cmd):
            if cmd[:3] == [backup.WRAPPER, "modules", "apply"]:
                at_apply.append(_free())
            return super().__call__(cmd)

    assert backup.restore(archive, yes=True, run=Probe()) == 0
    assert seen == [False, False], "a saver got in before or after the swap"
    assert at_apply == [True] and _free(), "the lock outlived the swap"


@posix
def test_a_rolled_back_swap_lets_go_before_the_features_are_applied(kit, monkeypatch):
    archive = backup.create()
    monkeypatch.setenv("SPOOLWARDEN_TEST_FAULT", "restore_after_swap")
    at_apply: list[bool] = []

    class Probe(Runner):
        def __call__(self, cmd):
            if cmd[:3] == [backup.WRAPPER, "modules", "apply"]:
                at_apply.append(_free())
            return super().__call__(cmd)

    assert backup.restore(archive, yes=True, run=Probe()) == 1
    assert at_apply == [True]


@posix
def test_remote_access_switched_on_while_443_is_checked_refuses_the_port(hub, monkeypatch):
    monkeypatch.setattr(config, "editing", config.editing)
    _port(monkeypatch)              # no root, no systemd, no drop-ins
    real = hubport.check_port

    def check(*a, **kw):
        out = real(*a, **kw)
        cfg = config.load()
        cfg["modules"] = {**cfg.get("modules", {}), "remote": True}
        config.save(cfg)
        return out

    monkeypatch.setattr(hubport, "check_port", check)
    before = _at("port")
    with pytest.raises(hubport.PortError):
        hubport.change_port("443", root=config.paths().etc.parent / "root", state=lambda _p: ("free", ""))
    assert _at("port") == before


def test_a_feature_switched_on_meanwhile_stays_on_with_an_old_settings_file():
    before = {"modules": {"server": True}}
    after = {**before, "modules": modules.module_map(modules.enabled(before) | {"web"}, before)}
    now = {"modules": {**{n: True for n in modules.enabled(before)}, "ai_intake": True}}
    saved = modules.enabled(config.with_changes(now, before, after))
    assert {"web", "ai_intake"} <= saved


def test_a_feature_an_old_settings_file_implied_can_still_be_switched_off():
    off = sorted(modules.LEGACY)[0]
    after = {"modules": modules.module_map(modules.LEGACY - {off}, {})}
    now = {"modules": {n: True for n in modules.LEGACY}}
    assert off not in modules.enabled(config.with_changes(now, {}, after))


@posix
def test_the_installer_keeps_a_change_saved_while_it_runs(hub, monkeypatch):
    monkeypatch.setattr(context, "_no_systemd", lambda: True)
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(context, "_run_apply", lambda **kw: 0)
    text = (ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    body = re.search(r"SPOOLWARDEN_NO_SYSTEMD=1 \"\$VENV/bin/python\" -I -c '\n(import os, sys\n.*?)\n'\n", text, re.S)[1]
    for name, value in (("FK_MODE", "server"), ("FK_SERVER", ""), ("FK_AI", ""), ("FK_HUB_PORT", ""),
                        ("FK_STATION_PORT", "")):
        monkeypatch.setenv(name, value)
    _race(lambda: exec(compile(body, "install.sh", "exec"), {}), (modules, "validate"))


def test_the_menu_says_so_when_it_cannot_undo_its_save(hub, monkeypatch):
    said: list[str] = []

    class Ui(_Ui):
        def error(self, text):
            said.append(text)

    def fail(self, done):
        raise OSError("no room")

    def busy(*_a):
        raise safe_fs.LockWaitExpired("another process holds X; nothing was changed")

    monkeypatch.setattr(config_menu._ConfigMenu, "write_secrets", fail)
    monkeypatch.setattr(config, "put_back", busy)
    menu = config_menu._ConfigMenu(config.load(), Ui())
    menu.staged = {"name": "From the menu"}
    menu.save()
    assert len(said) == 1 and "could not be undone" in said[0] and "nothing was" not in said[0], said
    assert menu.rc


def test_the_page_has_its_own_words_when_the_settings_are_busy():
    said = helper_server._translate_store_error(safe_fs.LockWaitExpired("another process holds X"))
    assert said.extra["code"] == "settings_busy"


def test_the_siem_save_passes_on_the_version_its_card_was_opened_with(monkeypatch):
    sent: list[dict] = []

    async def helper(req):
        sent.append(req)
        return {}

    async def quiet(*_a):
        pass

    monkeypatch.setattr(policy, "load_policy", lambda **_kw: {"siem": {}, "toggles": {}})
    monkeypatch.setattr(siem, "policy_changes", lambda *_a: {})
    monkeypatch.setattr(routes_audit_siem, "_before_audit_change", quiet)
    ctx = SimpleNamespace(page=SimpleNamespace(_helper=helper, audit=lambda *_a: None), emit=lambda *_a: None)
    request = SimpleNamespace(state=SimpleNamespace(enterprise_user=None))
    asyncio.run(routes_audit_siem.siem_save(ctx, request, {"syslog_port": 1514, "policy_version": 3}))
    assert sent[0]["policy_version"] == 3 and sent[0]["siem"] == {"syslog_port": 1514}


def test_the_siem_card_is_given_the_policy_version(monkeypatch):
    monkeypatch.setattr(policy, "public_policy", lambda **_kw: SimpleNamespace(version=7))
    monkeypatch.setattr(policy, "load_policy", lambda **_kw: {"siem": {}, "toggles": {}})
    monkeypatch.setattr(users, "get_secret", lambda _name: None)
    monkeypatch.setattr(siem, "status", lambda: {})
    got = asyncio.run(routes_audit_siem.siem_get(None, None, {}))
    assert got["policy_version"] == 7

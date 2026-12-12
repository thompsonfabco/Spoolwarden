"""Server wave 3, group install, RTA-X0320: switching remote access off also removes the certbot timer window
Spoolwarden set for it (certbot.timer.d drop-in), as uninstall does; the timer is back on certbot's own schedule."""
from __future__ import annotations

from pathlib import Path

from spoolwarden import apply, config, modules, remote
from spoolwarden.apply import Action

INSTALL = Path(__file__).resolve().parents[2] / "install"       # the shipped install folder (the executor's resources)


def _cfg(on: bool) -> dict:
    cfg = modules.set_mode(config.load(), "all-in-one")
    cfg["modules"]["web"] = True
    cfg["modules"]["remote"] = on
    cfg["web"] = {**cfg["web"], "public_url": "https://fk.example.org/filament"}
    cfg["remote"] = {**cfg["remote"], "acme_window": "03:10"}
    return cfg


def _kinds(cfg: dict) -> list[str]:
    return [a.kind for a in apply.plan(cfg, resolve=lambda h: [h])]


def test_x0320_remote_off_plans_the_window_drop_in_away():
    kinds = _kinds(_cfg(False))
    assert "remote_off" in kinds and "remote_unpin" in kinds
    assert kinds.index("remote_unpin") < kinds.index("daemon_reload")


def test_x0320_remote_never_configured_plans_nothing_for_it():
    assert "remote_unpin" not in _kinds({})


def test_x0320_the_planned_step_removes_the_drop_in(tmp_path):
    root = tmp_path / "root"
    dropin = root / remote.TIMER_DROPIN.lstrip("/")
    dropin.parent.mkdir(parents=True)
    dropin.write_text("[Timer]\n")
    apply.execute([Action("remote_unpin")], run=lambda cmd: None, resources=INSTALL, root=root)
    assert not dropin.exists()

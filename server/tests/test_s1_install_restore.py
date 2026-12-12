"""The restore says what happened to the Hub's services: a stop that leaves a unit running stops the restore before the
swap (RTA-X0032), a status that fails is not a finished restore (RTA-X0033), and an apply that fails keeps the Enterprise
database dump of the backup (RTA-X0037)."""
from __future__ import annotations

import sys

import pytest

from spoolwarden import backup, config
from test_backup import Runner, _wipe_and_change, kit  # noqa: F401  (a Hub's folders with a native inventory)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the restore's folder swap is POSIX")  # whole-module skip


class Units(Runner):
    """The restore's commands, with systemd answering: `stop` gives `stop_rc`, `is-active` gives `active_rc`, `status`
    gives `status_rc`; the apply gives `rc` as in Runner."""

    def __init__(self, rc=0, stop_rc=0, active_rc=3, status_rc=0):
        super().__init__(rc)
        self.stop_rc, self.active_rc, self.status_rc = stop_rc, active_rc, status_rc

    def __call__(self, cmd):
        self.cmds.append(cmd)
        if cmd[:2] == ["systemctl", "stop"] and len(cmd) > 3:
            return self.stop_rc
        if cmd[:2] == ["systemctl", "is-active"]:
            return self.active_rc
        if cmd == [backup.WRAPPER, "status"]:
            return self.status_rc
        return self.rc if cmd[:3] == [backup.WRAPPER, "modules", "apply"] else 0


@pytest.fixture
def systemd(monkeypatch):
    """The restore sees systemd (the commands still go to the test's runner)."""
    monkeypatch.setattr(backup.restore_flow, "_no_systemd", lambda: False)


def _config_bytes() -> bytes:
    etc = config.paths().etc
    return next((etc / n).read_bytes() for n in ("config.xml", "config.json") if (etc / n).exists())


def test_x0032_a_unit_still_running_after_the_stop_cancels_the_restore_before_the_swap(kit, systemd, capsys):  # noqa: F811
    z = backup.create()
    _wipe_and_change(kit)
    here = _config_bytes()
    run = Units(stop_rc=1, active_rc=0)
    assert backup.restore(z, yes=True, run=run) == 1
    out = capsys.readouterr().out
    assert "services could not be stopped; nothing was changed" in out
    assert _config_bytes() == here                                   # nothing was swapped in
    assert [backup.WRAPPER, "modules", "apply", "--no-pair"] in run.cmds     # and the Hub is started again


def test_x0032_a_stop_that_only_names_units_this_hub_lacks_goes_on(kit, systemd):  # noqa: F811
    z = backup.create()
    _wipe_and_change(kit)
    assert backup.restore(z, yes=True, run=Units(stop_rc=5, active_rc=3)) == 0


def test_x0033_a_status_that_fails_after_the_restore_is_not_a_finished_restore(kit, capsys):  # noqa: F811
    z = backup.create()
    _wipe_and_change(kit)
    assert backup.restore(z, yes=True, run=Units(status_rc=3)) == 1
    out = capsys.readouterr().out
    assert "Restored. The Hub is back." not in out and "sudo spoolwarden status" in out


def test_x0033_a_status_that_answers_ends_the_restore_with_its_line(kit, capsys):  # noqa: F811
    z = backup.create()
    _wipe_and_change(kit)
    assert backup.restore(z, yes=True, run=Units()) == 0
    assert capsys.readouterr().out.rstrip().endswith("Restored. The Hub is back.")

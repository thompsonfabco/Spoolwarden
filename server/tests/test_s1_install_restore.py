"""The restore says what happened to the Hub's services: a stop that leaves a unit running stops the restore before the
swap (RTA-X0032), a status that fails is not a finished restore (RTA-X0033), and an apply that fails keeps the Enterprise
database dump of the backup (RTA-X0037)."""
from __future__ import annotations

import sys

import pytest

from spoolwarden import backup, config
from test_backup import Runner, _wipe_and_change, kit  # noqa: F401  (a Hub's folders with a native inventory)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the restore's folder swap is POSIX")  # whole-module skip


READY = "spoolwarden.hub_ready"      # the module the restore runs to wait for the Hub's own rows


class Units(Runner):
    """The restore's commands, with systemd answering: `stop` gives `stop_rc`, `is-active` gives `active_rc`, `status`
    gives `status_rc`, the wait for the Hub gives `ready_rc`; the apply gives `rc` as in Runner."""

    def __init__(self, rc=0, stop_rc=0, active_rc=3, status_rc=0, ready_rc=0):
        super().__init__(rc)
        self.stop_rc, self.active_rc, self.status_rc, self.ready_rc = stop_rc, active_rc, status_rc, ready_rc

    def __call__(self, cmd):
        self.cmds.append(cmd)
        if cmd[-1:] == [READY]:
            return self.ready_rc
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


def test_x0033_a_hub_that_does_not_answer_after_the_wait_is_not_a_finished_restore(kit, capsys):  # noqa: F811
    z = backup.create()
    _wipe_and_change(kit)
    run = Units(ready_rc=1)
    assert backup.restore(z, yes=True, run=run) == 1
    out = capsys.readouterr().out
    assert "Restored. The Hub is back." not in out and "sudo spoolwarden status" in out
    assert [sys.executable, "-I", "-m", READY] in run.cmds          # isolated: root imports nothing from the folder it is in


def test_x0033_a_row_the_restore_does_not_bring_back_leaves_it_finished(kit, capsys):  # noqa: F811
    """A Weigh Station that is off, a missing AI key or devices out of date fail `status`, not the restore."""
    z = backup.create()
    _wipe_and_change(kit)
    assert backup.restore(z, yes=True, run=Units(status_rc=1, ready_rc=0)) == 0
    out = capsys.readouterr().out
    assert out.rstrip().endswith("Restored. The Hub is back.") and "not part of the restore" in out


def test_x0033_a_status_that_answers_ends_the_restore_with_its_line(kit, capsys):  # noqa: F811
    z = backup.create()
    _wipe_and_change(kit)
    assert backup.restore(z, yes=True, run=Units()) == 0
    assert capsys.readouterr().out.rstrip().endswith("Restored. The Hub is back.")


def test_x0037_a_failed_apply_keeps_the_enterprise_dump_and_restarts_nothing(kit, systemd, tmp_path, monkeypatch):  # noqa: F811
    flow = backup.restore_flow
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    dump = scratch / "spoolwarden.dump"
    dump.write_bytes(b"PGDMP the backup's database")
    monkeypatch.setattr(flow, "_modules_here", lambda: ["server", "enterprise"])
    monkeypatch.setattr(flow, "_audit_restore", lambda before: None)
    monkeypatch.setattr(flow.bio, "enterprise_restore", lambda path: pytest.fail("the database step ran"))
    backup.backups_dir().mkdir(mode=0o700, exist_ok=True)      # the installer makes it
    said, run = [], Units()

    class M:
        modules = ("server", "enterprise")      # the backup's features

    assert flow._finish_enterprise_and_services(M(), dump, None, 1, run, said.append) is True
    kept = [p for p in backup.backups_dir().iterdir() if p.name.endswith(".dump")]
    assert len(kept) == 1 and kept[0].read_bytes() == dump.read_bytes()
    assert f"enterprise db restore {kept[0]}" in " ".join(said)
    assert "with --disaster when the live database cannot be read" in " ".join(said)     # as enterprise_restore_next_step
    assert not any(c[:2] == ["systemctl", "try-restart"] for c in run.cmds)


def _rows(*states):
    """`status.rows` as a Hub answers it: the service, API and inventory rows, then rows of other groups."""
    from spoolwarden import status as st

    def rows(cfg=None, client_factory=None, *, live_key=True, station_pairing=None):
        assert live_key is False                      # the wait never tries the Anthropic key
        svc, api, inv = states
        yield st.Row(svc, "service of the Hub active", group="Hub", key="hub.service.hub")
        yield st.Row(api, "Spoolwarden API answering", group="Hub", key="hub.api")
        yield st.Row(inv, "inventory service answering", group="Hub", key="hub.inventory")
        yield st.Row(st.FAIL, "2 Klipper printers still report to another address", group="Printers",
                     key="printers.klipper-pending")
        pytest.fail("the wait read past the Hub's own rows")       # the station and key checks are never reached
    return rows


def test_x0033_the_wait_ends_as_soon_as_the_hubs_own_rows_answer(monkeypatch):
    from spoolwarden import status as st
    from spoolwarden import hub_ready
    looks = iter([(st.FAIL, st.FAIL, st.FAIL), (st.OK, st.FAIL, st.FAIL), (st.OK, st.OK, st.OK)])
    monkeypatch.setattr(st, "rows", lambda *a, **k: _rows(*next(looks))(*a, **k))
    now, slept = [0.0], []
    assert hub_ready.wait(clock=lambda: now[0], sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s))) == []
    assert len(slept) == 2                                # two looks failed, the third answered


def test_x0033_the_wait_is_bounded_and_names_what_does_not_answer(monkeypatch, capsys):
    from spoolwarden import status as st
    from spoolwarden import hub_ready
    monkeypatch.setattr(st, "rows", _rows(st.OK, st.FAIL, st.OK))
    now = [0.0]
    monkeypatch.setattr(hub_ready.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(hub_ready.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    assert hub_ready.main() == 1
    assert now[0] >= hub_ready.WAIT_SECONDS and now[0] < hub_ready.WAIT_SECONDS + 2 * hub_ready.POLL_SECONDS
    assert "Spoolwarden API answering" in capsys.readouterr().out


def test_the_restores_own_status_is_asked_as_found(kit):  # noqa: F811
    import os
    seen = []

    class Looks(Units):
        def __call__(self, cmd, *a, **k):
            if cmd[-1] == "status":
                seen.append(os.environ.get("SPOOLWARDEN_STATUS_AS_FOUND"))
            return super().__call__(cmd, *a, **k)

    z = backup.create()
    _wipe_and_change(kit)
    assert backup.restore(z, yes=True, run=Looks()) == 0
    assert seen == ["1"] and "SPOOLWARDEN_STATUS_AS_FOUND" not in os.environ

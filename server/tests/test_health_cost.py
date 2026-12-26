"""What GET /api/health keeps between requests, and that nothing wrong is kept longer than before."""
import subprocess
import time
from types import SimpleNamespace

import pytest

from spoolwarden import cli, status
from spoolwarden.api import middleware


class Systemd:
    """`systemctl` as the status rows start it; the units in `failed` are failed."""

    def __init__(self):
        self.failed, self.started = set(), []  # failed units; the command of each start

    def run(self, cmd, *args, **kwargs):
        if cmd[0] != "systemctl":
            return REAL_RUN(cmd, *args, **kwargs)
        self.started.append(list(cmd))
        units = [a for a in cmd[2:] if a.endswith((".service", ".timer"))]
        blocks = [f"ActiveState={'failed' if u in self.failed else 'inactive'}" for u in units]
        return SimpleNamespace(returncode=0, stdout="\n\n".join(blocks), stderr="")

    def job_asks(self) -> int:
        return sum(1 for c in self.started if c[1] == "show" and status.BUILD_UNIT in c)


REAL_RUN = subprocess.run  # for what is not systemctl


@pytest.fixture
def systemd(monkeypatch):
    fake = Systemd()
    monkeypatch.setattr(status.subprocess, "run", fake.run)
    monkeypatch.setattr(cli, "_no_systemd", lambda: False)
    return fake


@pytest.fixture
def later(monkeypatch):
    """Move the monotonic clock on by so many seconds."""
    moved, real = [0.0], time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + moved[0])
    return lambda seconds: moved.__setitem__(0, moved[0] + seconds)


def _failed(unit=status.BUILD_UNIT) -> bool:
    """One report's look at `unit`, as the Hub's request makes it."""
    token = status._ASKED_UNITS.set({})
    try:
        with status.kept_unit_answers():
            return status._unit_failure(unit) is not None
    finally:
        status._ASKED_UNITS.reset(token)


def test_a_failed_unit_appears_within_15_s_and_a_mended_one_goes_at_once(systemd, later):
    assert not _failed() and not _failed() and systemd.job_asks() == 1
    systemd.failed.add(status.BUILD_UNIT)
    later(status.UNITS_KEEP_S)
    assert status.UNITS_KEEP_S == 15 and _failed() and _failed() and systemd.job_asks() == 3  # a failure is not kept
    systemd.failed.clear()
    assert not _failed() and systemd.job_asks() == 4


def test_a_missing_systemctl_answer_is_never_kept(systemd, monkeypatch):
    monkeypatch.setattr(status, "_unit_answers", {})

    def gone(cmd, *args, **kwargs):
        raise OSError("no answer")

    with monkeypatch.context() as broken:
        broken.setattr(status.subprocess, "run", gone)
        assert not _failed()
    systemd.failed.add(status.BUILD_UNIT)
    assert _failed() and systemd.job_asks() == 1


def test_the_command_line_asks_fresh(systemd):
    for _ in range(2):
        token = status._ASKED_UNITS.set({})
        try:
            status._unit_failure(status.BUILD_UNIT)
        finally:
            status._ASKED_UNITS.reset(token)
    assert systemd.job_asks() == 2


def test_the_systemctl_starts_of_a_health_request(systemd):
    starts = []
    for _ in range(2):
        systemd.started.clear()
        assert middleware._current_checks()
        starts.append((len(systemd.started), systemd.job_asks()))
    assert starts == [(2, 1), (1, 0)]       # (all starts, of them for the job units): is-active stays

"""Update admission while the Hub's date and time are set: a printer state never passes for one after a later command."""
import random
from types import SimpleNamespace

import pytest

from spoolwarden import work_admission as work
from test_update_preflight import Clock, state  # noqa: F401

HOUR = 3600.0  # seconds
KINDS = {"one back": (-1,), "one forward": (1,), "forward, back": (1, -1), "back, forward": (-1, 1),
         "four at random": None}  # the settings of each kind of sequence: back (-1) and forward (1), in order


class Files:
    """The state files of `work_admission` in memory: the order of the times is under test here, not the disk."""

    def __init__(self, monkeypatch):
        self.data = {}      # {path: value}
        monkeypatch.setattr(work, "operational_state", SimpleNamespace(read=self.read, write=self.write))

    def read(self, path, default):
        return self.data.get(str(path), default)

    def write(self, path, value):
        self.data[str(path)] = value


def watcher(clock):
    """What the Hub's watcher publishes for the printer."""
    work.publish({"p": {**work.source("p", marked=True), "online": True}}, clock.time())


def test_a_state_from_before_a_command_never_passes_after_back_and_forward(state, monkeypatch):  # noqa: F811
    """The clock is set back, a command goes to the printer, the clock is set forward again: the state from before the
    command still looks older than the command, and a state after it passes."""
    printer, clock = SimpleNamespace(family="bambu", configured=True), Clock(monkeypatch)
    work.observe("p", "bambu", "IDLE")
    clock.now, clock.shift = clock.now + 10, -600.0
    with work.command("p"):
        pass
    clock.now, clock.shift = clock.now + 10, 0.0
    watcher(clock)
    with pytest.raises(work.WorkBusy):
        work.check_idle({"p": printer})
    clock.now += 1
    work.observe("p", "bambu", "IDLE")
    watcher(clock)
    work.check_idle({"p": printer})


def _sequence(rng, clock, signs):
    """One random order of a state, a command, the watcher's publications and the settings of the clock (5 s to 1 h).
    Returns (passed although the state is older than 120 s, passed although a command came after the state, passed)."""
    signs = signs or tuple(rng.choice((-1, 1)) for _ in range(4))
    events = ["set"] * len(signs) + ["command"] + ["observe"] * rng.randint(0, 2) + ["publish"] * 2
    rng.shuffle(events)
    settings = iter(signs)
    received = published = clock.now            # true times of the state's receipt and of the published one
    command = -float("inf")                     # true time of the last command
    work.observe("p", "bambu", "IDLE")
    for event in events + ["publish"]:
        clock.now += rng.uniform(0, 60)
        if event == "set":
            clock.shift += next(settings) * rng.uniform(5, HOUR)
        elif event == "command":
            with work.command("p"):
                command = clock.now
        elif event == "observe":
            work.observe("p", "bambu", "IDLE")
            received = clock.now
        else:
            watcher(clock)
            published = received
    try:
        work.check_idle({"p": SimpleNamespace(family="bambu", configured=True)})
    except work.WorkBusy:
        return False, False, False
    return clock.now - published > work.FRESH_SECONDS, published <= command, True


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_1500_random_sequences_admit_no_old_state_and_none_from_before_a_command(state, monkeypatch, kind):  # noqa: F811
    rng = random.Random(37)
    Files(monkeypatch)
    old = earlier = passed = 0
    for _ in range(1500):
        aged, before, admitted = _sequence(rng, Clock(monkeypatch), KINDS[kind])
        old, earlier, passed = old + aged, earlier + before, passed + admitted
    assert (old, earlier) == (0, 0)
    assert passed > 50                          # the runs are not empty: a state after the command does pass

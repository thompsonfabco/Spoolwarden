"""The collector places a printer's report before or after its enrollment while the Hub's date and time are set."""
from contextlib import nullcontext
from dataclasses import replace
import errno
import random
from types import SimpleNamespace

import pytest

from spoolwarden import elapsed
from spoolwarden.plugins.print_management import external_runs as ingest
from test_print_management_fleet import enabled  # noqa: F401
from test_x0296_live_targets import CASES, START, Feed

HOURS = 3600.0  # seconds
EPOCH = 10_000_000.0  # the true date and time at mark 0, so that a clock set 20 h back still gives a time after 1970


class Collector:
    """The real collector on a Feed's printer, with the store reduced to the enrollment and the database's own check.
    Times given as marks are true times: the date and time of a mark m is START + EPOCH + m."""

    def __init__(self, monkeypatch, feed, enrolled):
        self.feed = feed
        self.enrolled = START + EPOCH + enrolled        # the enrollment's time on the Hub's date and time
        self.generation = 3                             # the enrollment's number
        self.recorded, self.published, self.managed = [], [], []   # what reached the database, the page and the attempts
        self.asked = []                                 # marks at which the printer was asked for its job state again
        self.set_at = -float("inf")                     # mark of the last setting of the date and time
        self.last = None                                # the collector's last sample
        feed.shift = EPOCH
        monkeypatch.setattr(elapsed, "last_set", lambda: self.set_at, raising=False)    # what Linux reports
        evidence = SimpleNamespace(**dict.fromkeys(
            ("observation_id", "attempt_id", "run", "state", "artifact_digest", "plate_id", "operation_id", "proof")))
        observe = feed.reader.observe

        def sample(pid, **kw):
            self.last = replace(observe(pid, generation=1), managed_evidence=evidence)
            return self.last
        monkeypatch.setattr(feed.reader, "observe", sample)
        monkeypatch.setattr(feed.reader.gateway, "publish", lambda *args: self.published.append(args[-1]))
        monkeypatch.setattr(ingest.config, "load", lambda: {"modules": {"print_management": True}})
        monkeypatch.setattr(ingest.demo, "is_on", lambda: False)
        monkeypatch.setattr(ingest.service, "require_capability", lambda *a, **k: {"modules": {
            "print_management": True, "printers": True, "klipper": True}})
        monkeypatch.setattr(ingest.service, "capability_enabled", lambda *a, **k: True)
        monkeypatch.setattr(ingest.store, "get", lambda: SimpleNamespace(write=SimpleNamespace(task=lambda task: nullcontext(task))))
        runs = ingest.production_runs
        monkeypatch.setattr(runs, "targets", lambda tx, after: [("fixture", 1, "epoch")])
        monkeypatch.setattr(runs, "publish_health", lambda tx, draining: None)
        monkeypatch.setattr(runs, "reviewed_stations", lambda tx, ids: {})
        monkeypatch.setattr(runs, "record", self.record)
        monkeypatch.setattr(ingest.production_gateway_status, "enrollments",
                            lambda tx, ids: {"fixture": (self.generation, self.enrolled)})
        monkeypatch.setattr(ingest.production_jobs, "observe_attempt", lambda tx, **kw: self.managed.append(self.last))
        monkeypatch.setattr(ingest, "_references", lambda *args: ([], 0))
        if feed.manager.__class__.__name__ == "KlipperFamily":
            feed.conn.client = SimpleNamespace(query=self.answer)
        else:
            monkeypatch.setattr(feed.conn, "request_pushall", lambda: self.asked.append(feed.now))
        self.collector = ingest.ExternalRuns(feed.reader)

    def set_clock(self, offset):
        """Set the Hub's date and time to `offset` seconds from the true time."""
        self.feed.shift, self.set_at = EPOCH + offset, self.feed.now

    def enroll(self):
        """A new enrollment now, stamped with the Hub's date and time."""
        self.generation += 1
        self.enrolled = START + self.feed.now + self.feed.shift

    def answer(self, query):        # Moonraker's answer to a direct read of the job state
        self.asked.append(self.feed.now)
        return {"print_stats": {"state": "printing"}}

    def record(self, tx, pid, epoch, collector, sample, *rest, **kw):     # the database's own check of the times
        if sample.reported_at is not None and sample.reported_at >= self.enrolled and sample.sampled_at >= self.enrolled:
            self.recorded.append(sample)

    def tick(self):
        """One pass of the collector; the printer's worker then takes its next round."""
        self.collector.tick()
        conn = self.feed.conn
        if getattr(conn, "ask", None) is not None and conn.ask.is_set():
            conn.ask.clear()
            conn._read_job_state()

    def live(self):
        """The samples with a current job state that reached the page."""
        return [sample for sample in self.published if sample.connectivity == "online"]


# ---------- finding 1: a genuine printer after a clock correction ----------

@pytest.mark.parametrize("source", sorted(CASES))
def test_a_report_heard_under_an_early_clock_counts_once_the_clock_is_corrected(monkeypatch, enabled, source):
    """Enrolled long ago; the Hub's clock stood 20 h early when it heard the printer, then it was corrected."""
    feed = Feed(monkeypatch, source)
    run = Collector(monkeypatch, feed, enrolled=50)
    run.set_clock(-20 * HOURS)
    run.tick()                          # the collector reads the enrollment before the report
    feed.now = 101.0
    feed.send(CASES[source][0])
    feed.now = 103.0
    run.tick()
    assert run.recorded == []           # its time is before the enrollment on the early clock: the database refuses it
    feed.now = 104.0
    run.set_clock(0)
    run.tick()
    assert len(run.recorded) == 1 and run.recorded[0].reported_at == START + EPOCH + 101
    assert run.managed and run.live() and run.live()[-1].reported_at == START + EPOCH + 101


@pytest.mark.parametrize("source", sorted(CASES))
def test_a_report_from_before_the_first_read_is_asked_for_again(monkeypatch, enabled, source):
    """The printer was heard before the collector's first read, under an early clock: it is asked again, and its
    answer counts within the same interval, without a new job."""
    feed = Feed(monkeypatch, source)
    run = Collector(monkeypatch, feed, enrolled=50)
    run.set_clock(-20 * HOURS)
    feed.send(CASES[source][0])
    feed.now = 102.0
    run.set_clock(0)
    run.tick()
    assert (run.recorded, run.live(), run.managed, run.asked) == ([], [], [], [102.0])
    if source == "bambu":
        feed.send(CASES[source][0])     # the printer's answer to the pushall
    feed.now = 104.0
    run.tick()
    assert len(run.recorded) == 1 and run.recorded[0].reported_at == START + EPOCH + 102
    assert len(run.managed) == 1 and run.live()[-1].reported_at == START + EPOCH + 102
    feed.now = 120.0
    run.tick()
    assert run.asked == [102.0]         # placed: nothing more is asked


# ---------- findings 2 and 3: no sequence of settings lets in a report from before the enrollment ----------

@pytest.mark.parametrize("source", sorted(CASES))
@pytest.mark.parametrize("read_while_back", [False, True])
def test_a_report_from_before_the_enrollment_stays_out_after_back_and_forward(monkeypatch, enabled, source, read_while_back):
    """The report comes while the clock is an hour ahead; the clock is set back, the printer is enrolled, the clock goes
    forward again within 15 s of the report. Only a report the printer sends after the enrollment counts."""
    feed = Feed(monkeypatch, source)
    run = Collector(monkeypatch, feed, enrolled=50)
    run.set_clock(HOURS)
    feed.send(CASES[source][0])                 # true time 100, an hour ahead on the clock
    feed.now = 101.0
    run.set_clock(0)
    feed.now = 102.0
    run.enroll()                                # after the report
    if read_while_back:
        feed.now = 103.0
        run.tick()
    feed.now = 104.0
    run.set_clock(HOURS)
    feed.now = 105.0
    run.tick()
    outputs = run.recorded + run.published + run.managed
    assert all(sample.reported_mark is None or sample.reported_mark >= 102 for sample in outputs)
    if source == "bambu":
        feed.send(CASES[source][0])             # the printer's answer to the pushall
    feed.now = 107.0
    run.tick()
    outputs = run.recorded + run.published + run.managed
    assert run.recorded and all(sample.reported_mark is None or sample.reported_mark >= 102 for sample in outputs)


@pytest.mark.skipif(getattr(elapsed, "_NOTICE", None) is None, reason="only Linux reports a setting of the date and time")
def test_linux_reports_a_setting_of_the_date_and_time(monkeypatch):
    """The timer is armed and reports nothing while nobody sets the clock; the kernel's cancellation counts as a
    setting at the look that finds it, and the timer is armed again. Setting this machine's clock is not tried."""
    monkeypatch.setattr(elapsed, "_set_seen", elapsed._set_seen)     # the made setting must not reach other tests
    quiet = elapsed.last_set()
    assert elapsed.last_set() == quiet

    def cancelled(fd, size):
        raise OSError(errno.ECANCELED, "the date and time were set")
    with pytest.MonkeyPatch.context() as kernel:
        kernel.setattr(elapsed, "os", SimpleNamespace(read=cancelled))
        found = elapsed.last_set()
    assert quiet < found <= elapsed.seconds()
    assert elapsed.last_set() == found


def _sequence(rng, monkeypatch, source):
    """One random run of reports, enrollments, collector passes and settings of the clock (5 s to 1 h, either way).
    Returns (samples let in with a job report from before the current enrollment, genuine samples recorded)."""
    feed = Feed(monkeypatch, source)
    run = Collector(monkeypatch, feed, enrolled=feed.now - 50)
    enrolled = feed.now - 50                    # the true time of the current enrollment
    offset, wrong, genuine = 0.0, 0, 0
    seen = [0, 0, 0]                            # outputs already checked
    for _ in range(12):
        feed.now += rng.uniform(.5, 20)
        event = rng.choice(("set", "set", "report", "report", "enroll", "tick", "tick", "tick"))
        if event == "set":
            offset += rng.choice((-1, 1)) * rng.uniform(5, HOURS)
            run.set_clock(offset)
        elif event == "report":
            feed.send(CASES[source][0])
        elif event == "enroll":
            run.enroll()
            enrolled = feed.now
        else:
            run.tick()
            for i, outputs in enumerate((run.recorded, run.published, run.managed)):
                for sample in outputs[seen[i]:]:
                    if sample.reported_mark is not None and sample.reported_mark < enrolled:
                        wrong += 1
                    elif i == 0:
                        genuine += 1
                seen[i] = len(outputs)
    return wrong, genuine


@pytest.mark.parametrize("source", sorted(CASES))
def test_1500_random_sequences_let_in_no_report_from_before_the_enrollment(enabled, source):  # noqa: F811
    rng = random.Random(37)
    wrong = genuine = 0
    for _ in range(1500):
        with pytest.MonkeyPatch.context() as monkeypatch:
            more, good = _sequence(rng, monkeypatch, source)
        wrong, genuine = wrong + more, genuine + good
    assert wrong == 0
    assert genuine > 100                        # the runs are not empty: genuine reports do count


# ---------- finding 4: an enrollment made while the clock stood ahead ----------

@pytest.mark.parametrize("source", sorted(CASES))
@pytest.mark.parametrize("restart", [False, True], ids=["read-before-correction", "first-read-after-correction"])
def test_an_enrollment_stamped_ahead_lets_reports_in_within_one_interval(monkeypatch, enabled, source, restart):
    """Enrolled while the clock stood 20 h ahead, corrected later. Reports after the correction reach the page and the
    attempts at once (`restart`: the collector reads the enrollment only after the correction, as after a Hub restart).
    The database's own check of the times is not part of this test."""
    feed = Feed(monkeypatch, source)
    run = Collector(monkeypatch, feed, enrolled=100 + 20 * HOURS)
    run.set_clock(20 * HOURS)
    if not restart:
        run.tick()
    feed.now = 101.0
    run.set_clock(0)
    feed.now = 102.0
    feed.send(CASES[source][0])
    feed.now = 104.0
    run.tick()
    if restart:                                 # heard before the first read: asked again
        assert (run.live(), run.managed, run.asked) == ([], [], [104.0])
        if source == "bambu":
            feed.send(CASES[source][0])
        feed.now = 106.0
        run.tick()
    assert run.live() and run.live()[-1].reported_mark >= 102 and len(run.managed) == 1

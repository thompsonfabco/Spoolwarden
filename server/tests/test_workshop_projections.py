import datetime as dt
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from spoolwarden import printer_observations as observations, workshop_digest as digest


def moment(value):
    return dt.datetime.fromisoformat(value).timestamp()


def test_digest_due_on_completed_local_period_once_across_reload_and_fold(tmp_path, monkeypatch):
    path = tmp_path / "digests.json"
    monkeypatch.setattr(digest, "path", lambda: path)
    before = moment("2026-10-31T15:00:00-04:00")
    quiet = {"zone": "America/New_York", "enabled": True, "start": "22:00", "end": "07:00"}
    digest.settings("account-A", {"cadence": "daily", "quiet": quiet}, before)
    digest.settings("account-B", {"cadence": "weekly", "quiet": quiet}, before)
    for suffix in ("-04:00", "-05:00"):
        digest.tick(moment("2026-11-01T01:30:00" + suffix))
        assert "period" not in digest.settings("account-A")
    day = moment("2026-11-01T07:05:00-05:00")
    digest.tick(day)
    assert digest.settings("account-A")["period"] == "2026-11-01"
    assert "period" not in digest.settings("account-B")
    prior = path.read_bytes()
    digest.tick(day + 3600)
    assert path.read_bytes() == prior
    digest.settings("account-A", {"cadence": "off"}, day)
    assert digest.settings("account-A") == {"cadence": "off"}


def test_hourly_observations_keep_fold_gap_overlap_and_missing_time_distinct():
    zone = ZoneInfo("America/New_York")
    start = dt.datetime(2026, 11, 1, tzinfo=zone)
    end = dt.datetime(2026, 11, 2, tzinfo=zone)
    first = moment("2026-11-01T01:00:00-04:00")
    second = moment("2026-11-01T01:00:00-05:00")
    rows = [(first, first + 900, "busy"), (first + 600, first + 1200, "busy"),
            (second, second + 600, "offline")]
    hours = observations.heatmap(rows, start, end, end.timestamp(), "observed")
    assert len(hours) == 25 and hours[1]["hour"] != hours[2]["hour"]
    assert hours[1]["busy"] == 1200 and hours[1]["unknown"] == 2400 and hours[1]["utilization"] == 1
    assert hours[2]["offline"] == 600 and hours[2]["idle"] == 0 and hours[2]["utilization"] is None
    assert observations.heatmap(rows, start, end, end.timestamp(), "capacity")[1]["utilization"] == 1/3
    start, end = dt.datetime(2026, 3, 8, tzinfo=zone), dt.datetime(2026, 3, 9, tzinfo=zone)
    assert len(observations.heatmap([], start, end, end.timestamp(), "observed")) == 23


def test_recorder_never_bridges_restart_network_loss_or_long_gap(tmp_path, monkeypatch):
    path = tmp_path / "record.json"
    monkeypatch.setattr(observations, "_path", lambda pid: path)
    rec = observations.Recorder()
    for i, state, on in [(0, "IDLE", True), (60, "IDLE", True), (65, "RUNNING", True),
                         (125, "RUNNING", True), (400, "RUNNING", True), (425, None, False), (485, None, False)]:
        rec.observe("p", on, state, i, 1000 + i)
    observations.Recorder().observe("p", False, None, 900, 1900)
    assert observations.intervals("p") == [[1000, 1060, "idle"], [1065, 1125, "busy"], [1425, 1485, "offline"]]


def test_digest_delivers_one_hub_card_per_recipient_and_rechecks_access_on_reopen(tmp_path, monkeypatch):
    path = tmp_path / "digests.json"
    monkeypatch.setattr(digest, "path", lambda: path)
    baseline = moment("2026-12-01T15:00:00+00:00")
    now = moment("2026-12-02T09:00:00+00:00")
    for who in ("a", "b"):
        digest.settings(who, {"cadence": "daily", "quiet": {"zone": "UTC"}}, baseline)
    seen = []
    def authorized(start, end, printer, decision, days):
        if decision == "revoked":
            raise PermissionError("no grant")
        seen.append(decision)
        return []
    monkeypatch.setattr(digest.reports, "visible_usage", authorized)
    monkeypatch.setattr(digest, "scoped_events", lambda *args: [])
    for who in ("a", "b"):
        data = digest.view(who, who, now)
        assert data["id"] == digest.settings(who)["inbox"] and data["channel"] == "hub"
        snapshot = path.read_bytes()
        assert digest.view(who, who, now)["id"] == data["id"] and path.read_bytes() == snapshot
    assert digest.settings("a")["inbox"] != digest.settings("b")["inbox"] and seen == ["a", "a", "b", "b"]
    import pytest
    with pytest.raises(PermissionError):
        digest.view("a", "revoked", now)


def test_actual_hub_digest_reopens_the_same_card_after_app_restart(tmp_path, monkeypatch):
    from spoolwarden import config, modules, setup_code
    from test_setup_page import CODE, Helper, client, make
    for key in ("state", "etc"):
        folder = tmp_path / key
        folder.mkdir()
        monkeypatch.setenv("FK_" + key.upper(), str(folder))
    cfg = config.load()
    cfg["modules"] = {key: key in modules.MODES["server"] for key in modules.MODULES}
    cfg["web"] = {**cfg["web"], "lan": ["192.0.2.0/24"]}
    config.save(cfg)
    setup_code.write(CODE)
    yesterday = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)
    started = dt.datetime.combine(yesterday, dt.time(12), dt.timezone.utc)
    digest.settings("local-setup", {"cadence": "daily", "quiet": {"zone": "UTC"}}, started.timestamp())
    monkeypatch.setattr(digest.analytics, "_collect_entries", lambda *args, **kw: [
        ("p", "Printer", {"id":"1", "print_id":"run", "at": started.isoformat(), "grams": 30})])
    first, second = [client(make(tmp_path, Helper())).get("/setup/api/analytics/digest", headers={"X-Setup-Code": CODE})
                     for _ in range(2)]
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() and first.json()["summary"]["grams"] == "30"
    assert first.json()["id"] == digest.settings("local-setup")["inbox"]


def test_a_reader_without_a_verified_context_is_refused_before_the_record_is_opened(monkeypatch):
    from spoolwarden import audit_read

    opened = []
    monkeypatch.setattr(observations, "intervals", lambda pid: opened.append(pid) or [])
    now = dt.datetime.now(dt.timezone.utc)
    with pytest.raises(PermissionError):
        observations.scoped_intervals("P", now - dt.timedelta(days=1), now, audit_read.decide(None, unlocked=True))
    assert opened == []


def test_without_a_decision_every_recorded_row_comes_back_as_it_was_kept(monkeypatch):
    kept = [[50, 90, "idle"], [10, 40, "busy"], [90, 95, "online"], [95, 99, "fault"], [99, 120, "offline"]]
    monkeypatch.setattr(observations, "intervals", lambda pid: kept)
    now = dt.datetime.now(dt.timezone.utc)
    assert observations.scoped_intervals("P", now, now, None) == kept


def test_idle_time_counts_as_connected_with_enterprise(monkeypatch):
    # events only tell prints and outages; the recorded idle spans are the rest of the connected time
    from spoolwarden import printer_observations as po

    def at(seconds):
        return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).isoformat()

    events = [{"kind": "print.started", "subject": {"id": "S1"}, "at": at(1000), "data": {"run": "r"}},
              {"kind": "print.finished", "subject": {"id": "S1"}, "at": at(1600), "data": {"run": "r"}}]
    monkeypatch.setattr(po.workshop_digest, "scoped_events", lambda *a: iter(events))
    monkeypatch.setattr(po, "intervals", lambda pid: [[400, 1060, "idle"], [1060, 1540, "busy"],
                                                      [1540, 2200, "idle"], [2200, 2300, "offline"]])
    start, end = (dt.datetime.fromtimestamp(v, dt.timezone.utc) for v in (0, 3000))
    rows = po.scoped_intervals("S1", start, end, SimpleNamespace())
    assert sorted(rows) == [[400, 1000, "idle"], [1000, 1600, "busy"], [1600, 2200, "idle"]]

    def refused(*a):
        raise PermissionError("no caller")

    monkeypatch.setattr(po.workshop_digest, "scoped_events", refused)
    monkeypatch.setattr(po, "intervals", lambda pid: pytest.fail("read for a refused caller"))
    with pytest.raises(PermissionError):
        po.scoped_intervals("S1", start, end, SimpleNamespace())

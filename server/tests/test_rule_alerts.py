"""The rule action `hub.send_alert`: one alert for the event that set a rule off, limited per hour, on a Home Hub
and on PostgreSQL."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.testclient import TestClient

from spoolwarden import (alerts, cli, config, datastore_mode, demo, enterprise, event_sink, events, pairing, rule_alerts,
                         rule_execution, rule_journal, rules, setting_keys)
from spoolwarden.modules import ModuleError
from spoolwarden.api import create_app

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
import test_rule_dispatch as dispatch_tests
from test_hub_page_audit import _serve, hub_app  # noqa: F401 - fixture
from test_hub_presets_ui import AsHttps
from test_rule_dispatch import hub  # noqa: F401 - fixture
from w2c01_lib import drive

ROOT = Path(__file__).resolve().parents[2]  # the repository, for the catalogues
PRINTER = {"type": "printer", "id": "p-3", "name": "Workshop X1"}  # subject of the test events
MESSAGE = "Look at the print farm"  # the message of the test rules


def _rule(key="night", **changes):
    return {"key": key, "trigger": "print.failed", "action": "hub.send_alert",
            "arguments": {"message": MESSAGE, "severity": "bad"}, "enabled": True, **changes}


@pytest.fixture(params=["files", "pg"])  # a Home Hub, and PostgreSQL
def site(request, tmp_path, monkeypatch):
    """A Hub with one alert rule and a journal at the present head."""
    if request.param == "pg":
        request.getfixturevalue("hub")
        save = dispatch_tests._save
    else:
        monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
        (tmp_path / "etc").mkdir(exist_ok=True)
        monkeypatch.setattr(datastore_mode, "read_mode",  # the file's tests are on the Enterprise list
                            lambda path=None: datastore_mode.ModeState(datastore_mode.HOME))

        def save(rules_list):
            cfg = config.load()
            cfg["operational_rules"] = rules_list
            config.save(cfg)
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())
    alerts.reset()
    save([_rule()])
    loop = dispatch_tests._loop(monkeypatch)
    loop.tick()
    yield SimpleNamespace(save=save, loop=loop, kind=request.param)
    alerts.reset()


def _fail(job="gear.3mf", **kw):
    return events.store().write("print.failed", PRINTER, {"type": "hub"}, {"reason": "unknown", "job": job}, **kw)["id"]


def _alerts():
    return events.store().read(kinds=("rule.alert",), newest=500)["events"]


def _queue():
    return [(row["event_id"], row["status"], row.get("reason"))
            for row in rule_journal.RuleJournal().overview()["pending"]]


def test_a_real_event_gives_one_alert_with_its_subject_and_not_its_job(site, caplog):
    caplog.set_level(logging.INFO)
    event = _fail()
    site.loop.tick()
    site.loop.tick()
    [alert] = _alerts()
    assert alert["subject"] == PRINTER and alert["severity"] == "bad" and alert["actor"]["type"] == "hub"
    assert alert["data"] == {"rule": "night", "message": MESSAGE, "trigger": "print.failed", "event": str(event)}
    assert _queue() == [] and MESSAGE not in caplog.text and "gear.3mf" not in json.dumps(alert)
    assert alerts.is_alert(alert, alerts.load())


def test_the_queue_holds_no_message_in_a_log_line_and_the_switch_only_stops_the_alert(site, caplog):
    caplog.set_level(logging.INFO)
    alerts.save({"types": {"rule": False}})
    _fail()
    site.loop.tick()
    [alert] = _alerts()
    assert not alerts.is_alert(alert, alerts.load()) and MESSAGE not in caplog.text


@pytest.mark.parametrize("change", ["off", "changed", "old", "demo"])
def test_a_rule_without_present_authority_sends_nothing(site, monkeypatch, change):
    at = datetime.now(timezone.utc) - timedelta(hours=2) if change == "old" else None
    _fail(now=at)
    assert site.loop.rule_journal.poll() == 1
    if change == "off":
        site.save([_rule(enabled=False)])
    elif change == "changed":
        site.save([_rule(arguments={"message": "Other", "severity": "info"})])
    with monkeypatch.context() as away:
        if change == "demo":
            away.setattr(demo, "is_on", lambda: True)
        site.loop.tick()
    assert _alerts() == []


@pytest.mark.parametrize("arguments", [
    {"message": "", "severity": "bad"}, {"message": "x" * 121, "severity": "bad"}, {"message": " x", "severity": "bad"},
    {"message": "a\nb", "severity": "bad"}, {"message": 1, "severity": "bad"}, {"message": "x", "severity": "loud"},
    {"message": "x"}, {"message": "x", "severity": "bad", "more": "y"}])
def test_a_bad_argument_is_refused_when_it_is_saved(arguments):
    with pytest.raises(ValueError):
        setting_keys._operational_rules([_rule(arguments=arguments)], {})


def test_a_rule_is_saved_with_no_module_on_and_cannot_be_set_off_by_an_alert():
    setting_keys._operational_rules([_rule(arguments={"message": "x" * 120, "severity": "info"})], {})
    with pytest.raises(ValueError):
        setting_keys._operational_rules([_rule(trigger="rule.alert")], {})


def test_the_tenth_alert_of_a_rule_says_that_no_more_are_sent(site):
    for _ in range(11):
        _fail()
    site.loop.tick()
    sent = _alerts()
    assert len(sent) == 10 and [a["data"].get("held") for a in sent] == [None] * 9 + ["yes"]
    assert [row[1:] for row in _queue()] == [("denied", "too_many")]


def test_sixty_an_hour_over_all_rules_also_after_a_restart(site):
    """100 events, 9 matching rules and 200 kept denied rows drain over some rounds."""
    site.save([_rule(f"r{i}", arguments={"message": MESSAGE, "severity": "warn"}) for i in range(9)])
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    for _ in range(23):
        _fail(now=old)
    for _ in range(3):
        site.loop.tick()
    assert [r[1] for r in _queue()] == ["denied"] * 200 and _alerts() == []
    for _ in range(100):
        _fail()
    for round_ in range(12):
        if round_ == 2:  # the Hub restarts: a journal opened anew
            site.loop.rule_journal = rule_journal.RuleJournal()
        site.loop.tick()
    rows = _queue()
    assert len(_alerts()) == 60 and len(rows) == 200 and {r[1] for r in rows} == {"denied"}
    assert len({(a["data"]["rule"], a["data"]["event"]) for a in _alerts()}) == 60


def test_planning_stops_at_a_full_queue_and_goes_on_when_it_has_room(site, monkeypatch):
    """Event by event, the cursor after each."""
    monkeypatch.setattr(rule_journal, "MAX_PENDING", 3)
    events_ = [_fail() for _ in range(5)]
    journal = site.loop.rule_journal
    assert journal.poll() == 3 and journal.poll() == 0
    assert [row[0] for row in _queue()] == events_[:3]
    assert journal.overview()["cursor"] == events_[2]
    assert rule_execution.dispatch(journal) == 3 and journal.poll() == 2
    assert [row[0] for row in _queue()] == events_[3:]


def test_a_restart_in_the_middle_sends_none_twice(site, monkeypatch):
    monkeypatch.setattr(rule_execution, "MAX_PER_ROUND", 3)
    events_ = [_fail() for _ in range(5)]
    site.loop.tick()
    site.loop.rule_journal = rule_journal.RuleJournal()
    site.loop.tick()
    site.loop.tick()
    assert [a["data"]["event"] for a in _alerts()] == [str(e) for e in events_] and _queue() == []


@pytest.mark.parametrize("how", ["no_answer", "raises", "stored_then_raises"])
def test_a_write_without_a_clear_answer_is_uncertain_and_not_sent_again(site, monkeypatch, how):
    real = event_sink.emit

    def emit(*args, **kw):
        if how == "stored_then_raises":
            real(*args, **kw)
        if how != "no_answer":
            raise OSError("gone")

    event = _fail()
    with monkeypatch.context() as away:
        away.setattr(event_sink, "emit", emit)
        site.loop.tick()
    site.loop.tick()
    assert _queue() == [(event, "claimed", "uncertain")]
    assert len(_alerts()) == (1 if how == "stored_then_raises" else 0)


@pytest.mark.parametrize("what", ["settings", "count"])
def test_what_cannot_be_read_leaves_the_row_waiting_and_the_round_goes_on(site, monkeypatch, what):
    """The other rule of the same event is sent meanwhile."""
    site.save([_rule("a"), _rule("b")])
    event = _fail()
    real, asked = rule_alerts._recorded if what == "settings" else rule_alerts._sent, []

    def once(*args):
        asked.append(1)
        if len(asked) == 1:
            raise ModuleError("cannot be read")
        return real(*args)

    with monkeypatch.context() as away:
        away.setattr(rule_alerts, "_recorded" if what == "settings" else "_sent", once)
        site.loop.tick()
    assert _queue() == [(event, "pending", None)] and [a["data"]["rule"] for a in _alerts()] == ["b"]
    site.loop.tick()
    assert _queue() == [] and len(_alerts()) == 2


@pytest.mark.parametrize("call", [2, 3])
def test_a_count_that_cannot_be_read_after_the_claim_leaves_the_row_waiting(site, monkeypatch, call):
    real, asked = rule_alerts._sent, []

    def sent(journal):
        asked.append(1)
        if len(asked) == call:
            raise ModuleError("cannot be read")
        return real(journal)

    event = _fail()
    with monkeypatch.context() as away:
        away.setattr(rule_alerts, "_sent", sent)
        site.loop.tick()
    assert _queue() == [(event, "pending", None)] and _alerts() == []
    site.loop.tick()
    assert _queue() == [] and len(_alerts()) == 1


def test_an_unreadable_policy_is_not_taken_for_recorded(monkeypatch):
    monkeypatch.setattr(enterprise, "is_enabled", lambda: True)
    monkeypatch.setattr(event_sink, "_audit_toggles", Mock(side_effect=OSError("gone")))
    assert event_sink.is_recorded("rule.alert") is True
    with pytest.raises(OSError):
        event_sink.is_recorded("rule.alert", strict=True)


def test_with_the_activity_audit_off_the_rule_is_not_allowed(site, monkeypatch):
    event = _fail()
    with monkeypatch.context() as away:
        away.setattr(event_sink, "is_recorded", lambda kind, strict=False: False)
        site.loop.tick()
    assert _queue() == [(event, "denied", "not_allowed")] and _alerts() == []
    assert site.loop.rule_journal.settle("night", event, authorize=lambda intent: True,
                                         audit=lambda intent, status: True) == "discarded"


def test_a_denied_row_is_discarded_with_the_core_s_record(site, monkeypatch):
    event = _fail()
    with monkeypatch.context() as away:
        away.setattr(event_sink, "is_recorded", lambda kind, strict=False: False)
        site.loop.tick()
    assert rule_execution.discard(site.loop.rule_journal, "night", event) == "discarded" and _queue() == []


def test_the_alert_reaches_the_page_the_phone_s_list_and_the_command_line(site, tmp_path, capsys):
    event = _fail()
    site.loop.tick()
    pairing.make_cert("fkhost", [], config.paths().etc)
    client = TestClient(create_app(sm=Mock()))
    quiet = event_sink.sink()
    event_sink.set_sink(None)
    token = pairing.redeem_code(pairing.issue("Pixel").code)
    event_sink.set_sink(quiet)
    body = client.get("/api/events?alert=1", headers={"Authorization": "Bearer " + token}).json()
    [seen] = [e for e in body["events"] if e["kind"] == "rule.alert"]
    assert seen["title"] == MESSAGE and seen["alert"] is True
    assert seen["text"] == f"Rule night, set off by event {event}: Workshop X1."
    assert seen["action"] == {"place": "printer", "id": "p-3"}
    capsys.readouterr()
    assert cli.main(["events", "--kind", "rule"]) == 0
    assert MESSAGE in capsys.readouterr().out


@pytest.mark.parametrize("language, words", [("en", "are not sent"), ("de", "nicht gesendet"), ("ru", "не отправля")])
def test_the_limit_texts_say_that_further_alerts_are_not_sent(language, words):
    found = (ROOT / "strings" / f"{language}.json").read_text(encoding="utf-8")
    for key in ("alert_text_rule_held", "settings_rule_reason_too_many"):
        [line] = [ln for ln in found.splitlines() if ln.strip().startswith(f'"{key}":')]
        assert words in line


def test_the_rule_type_is_an_alert_type_on_by_default():
    assert alerts.load()["types"]["rule"] is True
    assert "hub.send_alert" in rules.configured_registry({}).keys()


@pytest.mark.browser_audit
@pytest.mark.parametrize("lang", ["en", "de", "ru"])
def test_the_page_shows_the_alert_and_its_switch_in_its_language(hub_app, tmp_path, monkeypatch, lang):  # noqa: F811
    monkeypatch.setenv("SPOOLWARDEN_STRINGS_DIR", str(ROOT / "strings"))
    words = json.loads((ROOT / "strings" / f"{lang}.json").read_text("utf-8"))
    event = events.store().write("rule.alert", PRINTER, {"type": "hub"},
                                 {"rule": "night", "message": MESSAGE, "trigger": "print.failed", "event": "7",
                                  "held": "yes"}, severity="bad")
    assert event["id"]
    app = AsHttps(hub_app[0])

    async def initial(scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/setup":
            headers = [(k, v) for k, v in scope["headers"] if k != b"accept-language"]
            scope = dict(scope, headers=headers + [(b"accept-language", lang.encode())])
        return await app(scope, receive, send)

    running = _serve(initial, hub_app[1])
    arm = (f'localStorage.setItem("spoolwarden.language","{lang}");'
           f'document.cookie="spoolwarden_lang={lang}; path=/";window.locale="{lang}";')
    try:
        out = drive(running.url + "/setup", tmp_path, f"alert_{lang}", """
await pageUp();
await until(()=>document.documentElement.lang===window.locale,"loaded locale");
const banner=await until(()=>$(".alert-host .banner"),"the banner");
const said=banner.textContent;
const link=$("a.btn",banner)&&$("a.btn",banner).getAttribute("href");
location.hash="#settings/alerts";
await unlockWithCode();
const box=await until(()=>$("#set-alerts")&&$("#set-alerts").elements["rule"],"the switch");
return {said,link,on:box.checked,group:$("#set-alerts").textContent};
""", arm)
    finally:
        running.stop()
    about = words["alert_text_rule_about"].replace("{rule}", "night").replace("{event}", "7").replace(
        "{subject}", PRINTER["name"])
    assert MESSAGE in out["said"] and about in out["said"] and words["alert_text_rule_held"] in out["said"]
    assert out["link"] == "#printers/p-3" and out["on"] is True and words["alerts_type_rule"] in out["group"]


@pytest.mark.parametrize("action", ["print_management.request_recompute", "print_management.recompute_schedule"])
def test_pg_a_waiting_recompute_rule_holds_no_alert(hub, monkeypatch, action):
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())
    monkeypatch.setattr(rule_execution, "MAX_PER_ROUND", 3)  # fewer than the waiting rows
    alerts.reset()
    dispatch_tests._save([dispatch_tests._rule(action=action), _rule()], draining=True)
    events_ = [_fail() for _ in range(6)]
    for _ in range(3):
        hub.loop.tick()
    assert [a["data"]["event"] for a in _alerts()] == [str(e) for e in events_]
    assert _queue() == [(e, "pending", None) for e in events_]
    monkeypatch.setattr(rule_execution, "MAX_AGE", 0.0)  # an hour later the waiting rows are still denied
    for _ in range(2):
        hub.loop.tick()
    assert _queue() == [(e, "denied", "too_old") for e in events_]


def test_an_alert_that_cannot_be_read_back_is_uncertain_and_the_round_goes_on(site, monkeypatch):
    real_emit, real_sent = event_sink.emit, rule_alerts._sent
    broken = []  # filled by the first write: the next read of the sent alerts fails
    written = []  # the alerts written

    def emit(kind, *args, **kw):
        event = real_emit(kind, *args, **kw)
        if kind == "rule.alert":
            if not written:
                broken.append(True)
            written.append(event)
        return event

    def sent(journal):
        if broken:
            broken.clear()
            raise ModuleError("gone")
        return real_sent(journal)

    first, second = _fail(), _fail()
    monkeypatch.setattr(event_sink, "emit", emit)
    monkeypatch.setattr(rule_alerts, "_sent", sent)
    site.loop.tick()
    site.loop.tick()
    assert _queue() == [(first, "claimed", "uncertain")]
    assert [a["data"]["event"] for a in _alerts()] == [str(first), str(second)]


def test_the_russian_limit_text_names_a_duration_not_a_clock_time():
    words = json.loads((ROOT / "strings" / "ru.json").read_text(encoding="utf-8"))
    assert words["alert_text_rule_held"].endswith("не более часа.")

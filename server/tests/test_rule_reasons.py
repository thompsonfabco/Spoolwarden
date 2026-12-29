"""Every denied or unfinished rule action says why (OD-21, OD-19): the codes, their words, and a rule without owner."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import (alerts_cli, cli, config, event_kinds, events, moved_store, operational_state, rule_execution,
                         rule_journal)
from spoolwarden.core import plugins
from spoolwarden.enterprise.store import reverse_export_writers
from spoolwarden.enterprise.store.reverse_export_files import Data, Out
from spoolwarden.import_adapters import core, state
from spoolwarden.plugins.print_management import assignment_rules

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
import test_enterprise_pg_schema_gate as gate
import test_rule_dispatch as dispatch_tests
from test_hub_page_audit import _serve, hub_app  # noqa: F401 - fixture
from test_hub_presets_ui import AsHttps
from test_rule_dispatch import _effect, _fail, _rule, _save, hub  # noqa: F401 - fixture
from w2c01_lib import drive

ROOT = Path(__file__).resolve().parents[2]  # the repository, for the catalogues
OTHER = "print_management.recompute_schedule"  # the second action of print management, denied from the round
SECRET = "password=hunter2-token"  # what an exception must not leave behind


def _reasons(journal=None):
    """(event, rule, status, reason) of every row, read by a journal opened anew."""
    view = (journal or rule_journal.RuleJournal()).overview()
    return [(row["event_id"], row["rule"], row["status"], row.get("reason")) for row in view["pending"]]


def _without(monkeypatch, action):
    """Take one action and its executor out of print management, as a release without them would."""
    real = plugins.enabled_trusted_plugins
    monkeypatch.setattr(plugins, "enabled_trusted_plugins", lambda cfg=None: tuple(
        replace(p, rule_actions=tuple(s for s in p.rule_actions if s.key != action),
                rule_executors=tuple(s for s in p.rule_executors if s.key != action)) for p in real(cfg)))


def _cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr(alerts_cli, "_need_root", lambda tail: None)
    capsys.readouterr()
    assert cli.main(["alerts", "rules", *argv]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("code", ["rule_changed", "event_gone", "too_old", "not_allowed", "owner_missing", "failed"])
def test_pg_each_cause_leaves_its_code(hub, monkeypatch, code):
    if code == "not_allowed":
        _save([_rule(action=OTHER, arguments={"scope": "x" * 161})])  # longer than the audit holds
    event = _fail(now=datetime.now(timezone.utc) - timedelta(hours=2) if code == "too_old" else None)
    assert hub.loop.rule_journal.poll() == 1
    if code == "rule_changed":
        _save([_rule(arguments={"scope": "s-2"})])
    elif code == "event_gone":
        store = type(events.store())
        real = store.get
        monkeypatch.setattr(store, "get", lambda self, eid, **kw: None if eid == event else real(self, eid, **kw))
    elif code == "owner_missing":
        _without(monkeypatch, "print_management.request_recompute")
    elif code == "failed":
        monkeypatch.setattr(assignment_rules, "execute_request_recompute", Mock(side_effect=RuntimeError("boom")))
    hub.loop.tick()
    status = "claimed" if code == "failed" else "denied"
    assert _reasons() == [(event, "failure", status, code)]
    assert hub.owner.execute("SELECT status, reason FROM ops.rule_intent").fetchall() == [(status, code)]


def test_pg_a_restore_leaves_its_code(hub, pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    dispatch_tests.test_pg_a_restore_never_runs_what_was_planned(hub, pg_cluster, pg_db, pg_role_conn, tmp_path,
                                                                 monkeypatch)
    assert [reason for *_, reason in _reasons()] == ["restored", None, None]


@pytest.mark.parametrize("gone", ["action", "trigger"])
def test_pg_a_rule_without_its_owner_stops_only_itself(hub, monkeypatch, gone):
    first = _rule("a", action=OTHER) if gone == "action" else _rule("a", trigger="print.finished")
    _save([first, _rule("b")])
    old = events.store().write(first["trigger"], dispatch_tests.PRINTER, dispatch_tests.HUB,
                               {"reason": "unknown"} if gone == "action" else {})["id"]
    assert hub.loop.rule_journal.poll() >= 1
    if gone == "action":
        _without(monkeypatch, OTHER)
    else:
        monkeypatch.delitem(event_kinds.KINDS, "print.finished")
    new = _fail()
    hub.loop.tick()
    assert _effect(hub.owner) == new
    assert _reasons() == [(old, "a", "denied", "owner_missing")]


@pytest.mark.parametrize("broken", [{"surprise": 1}, {"arguments": {}}])
def test_pg_a_list_broken_in_another_way_still_stops(hub, monkeypatch, broken):
    cfg = config.load()
    cfg["operational_rules"] = [_rule(), _rule("b", **broken)]
    hub.loop.rule_journal.config_loader = lambda: cfg
    with pytest.raises(ValueError):
        hub.loop.rule_journal.poll()


def test_pg_a_switched_off_module_does_not_keep_its_rows(hub):
    event = _fail()
    assert hub.loop.rule_journal.poll() == 1
    cfg = config.load()
    cfg["modules"] = {**cfg["modules"], "print_management": False}
    journal = rule_journal.RuleJournal(config_loader=lambda: cfg)
    assert journal.poll() == 0
    assert rule_execution.dispatch(journal) == 0
    assert _reasons() == [(event, "failure", "denied", "owner_missing")]


def test_pg_an_exception_leaves_only_the_code(hub, monkeypatch, capsys):
    monkeypatch.setattr(assignment_rules, "execute_request_recompute", Mock(side_effect=RuntimeError(SECRET)))
    event = _fail()
    hub.loop.tick()
    stored = hub.owner.execute("SELECT * FROM ops.rule_intent").fetchall()
    page = json.dumps(rule_journal.RuleJournal().overview())  # what the page's route answers
    said, as_json = _cli(monkeypatch, capsys), _cli(monkeypatch, capsys, "--json")
    assert _reasons() == [(event, "failure", "claimed", "failed")]
    assert "hunter2" not in str(stored) + page + said + as_json
    assert "REASON" in said and "Not finished" in said
    assert [row["reason"] for row in json.loads(as_json)["pending"]] == ["failed"]


def _old_journal(head):
    """The pending list of a 0.8.2 journal file: no row holds a reason."""
    return {"version": 1, "cursor": head, "pending": [
        {"rule": f"r{i}", "event_id": head, "action": "print_management.request_recompute",
         "arguments": [["scope", "s-1"]], "status": status}
        for i, status in enumerate(("pending", "denied", "claimed"))]}


def test_a_journal_file_without_reasons_is_shown_without_one(tmp_path):
    path = tmp_path / "state" / rule_journal.FILE
    path.parent.mkdir()
    operational_state.write(path, _old_journal(3))
    store = SimpleNamespace(last_id=lambda: 3)
    view = rule_journal.RuleJournal(path=path, store=store).overview()
    assert [row["status"] for row in view["pending"]] == ["pending", "denied", "claimed"]
    assert not any("reason" in row for row in view["pending"])


def test_pg_a_journal_file_without_reasons_is_imported_and_shown(hub, tmp_path, monkeypatch, capsys):
    head = _fail()
    source = core.Source(tmp_path / "old-etc", tmp_path / "old-state", tmp_path / "web", tmp_path / "inventory")
    source.state.mkdir()
    (source.state / rule_journal.FILE).write_text(json.dumps(_old_journal(head)), encoding="utf-8")
    result = core.run(state.ADAPTERS[0], source)
    assert not result.refused
    hub.owner.execute("DELETE FROM ops.rule_cursor")
    with moved_store.write() as tx:
        for row in result.rows:
            (rule_journal._CURSOR.put if row.table == "ops.rule_cursor" else rule_journal._INTENTS.add)(tx, row.values)
    assert [(rule, reason) for _event, rule, _status, reason in _reasons()] == [("r0", None), ("r1", None),
                                                                                  ("r2", None)]
    said = [line.rstrip() for line in _cli(monkeypatch, capsys).splitlines()]
    assert any(line.endswith("denied") for line in said) and any(line.endswith("pending") for line in said)


def test_pg_the_exported_file_holds_no_reason(hub, tmp_path):
    event = _fail(now=datetime.now(timezone.utc) - timedelta(hours=2))
    hub.loop.tick()
    assert _reasons() == [(event, "failure", "denied", "too_old")]
    top = tmp_path / "export"
    top.mkdir()
    reverse_export_writers._w_rules(Data(hub.owner), Out(top))
    written = json.loads((top / "state" / rule_journal.FILE).read_text(encoding="utf-8"))
    assert [row["status"] for row in written["pending"]] == ["denied"]
    assert set(written["pending"][0]) <= {"rule", "event_id", "action", "arguments", "status", "definition",
                                          "event_digest"}


def test_pg_the_migration_goes_up_and_down_with_rows(pg_cluster, pg_template_db):
    migration = next(m for m in gate._above_base() if m.path.name == "0085_w01_rule_reason.sql")
    insert = "INSERT INTO ops.rule_intent (rule, event_id, action, status) VALUES ('r', 1, 'a', 'denied')"
    with gate._fresh_owner_db(pg_cluster) as (dbname, owner):
        gate._up(owner, migration.version - 1)
        gate._seed(pg_cluster, dbname, [insert])
        gate._up(owner, migration.version)
        with gate._superuser(pg_cluster, dbname) as db:
            db.execute("UPDATE ops.rule_intent SET reason = 'too_old'")
        gate._down_one(pg_cluster, dbname, migration)
        with gate._superuser(pg_cluster, dbname) as db:
            assert db.execute("SELECT * FROM ops.rule_intent").fetchone()[:2] == ("r", 1)
        gate._up(owner, migration.version)
        with gate._superuser(pg_cluster, dbname) as db:
            assert db.execute("SELECT rule, reason FROM ops.rule_intent").fetchall() == [("r", None)]


@pytest.mark.browser_audit
@pytest.mark.parametrize("lang", ["en", "de", "ru"])
def test_the_queue_shows_the_reason_in_words(hub_app, tmp_path, monkeypatch, lang):  # noqa: F811
    monkeypatch.setenv("SPOOLWARDEN_STRINGS_DIR", str(ROOT / "strings"))
    words = json.loads((ROOT / "strings" / f"{lang}.json").read_text("utf-8"))
    for _ in range(3):
        events.store().write("print.failed", dispatch_tests.PRINTER, dispatch_tests.HUB, {"reason": "unknown"})
    head = events.store().last_id()
    rows = [{"rule": "a-rule-with-a-long-name-and-no-space-in-it.for-the-narrow-screen", "event_id": head,
             "action": "print_management.request_recompute", "arguments": [], "status": status, **extra}
            for status, extra in (("denied", {"reason": "owner_missing"}), ("claimed", {}), ("denied", {}))]
    for index, row in enumerate(rows):
        row["rule"] += str(index)
    path = config.paths().state / rule_journal.FILE
    operational_state.write(path, {"version": 1, "cursor": head, "pending": rows})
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
        out = drive(running.url + "/setup", tmp_path, f"queue_{lang}", """
location.hash="#settings/alerts";
await pageUp();
await until(()=>document.documentElement.lang===window.locale,"loaded locale");
await unlockWithCode();
const button=await until(()=>$('.settings__group[data-id="alerts"] [data-action="rule-queue"]'),"the button");
button.click();
const items=await until(()=>{const found=[...document.querySelectorAll('.settings__group[data-id="alerts"] li')];return found.length===3&&found},"the rows");
const doc=document.documentElement;
return {rows:items.map(li=>$("span",li).textContent),wide:doc.scrollWidth-doc.clientWidth,over:items.map(li=>Math.round(li.getBoundingClientRect().right)-doc.clientWidth)};
""", arm, width=390)
    finally:
        running.stop()
    assert out["rows"][0].endswith(words["settings_rule_reason_owner_missing"])
    assert out["rows"][1].endswith(words["settings_rule_reason_failed"])
    assert out["rows"][2].endswith(words["settings_rule_denied"])
    assert out["wide"] <= 0 and all(over <= 0 for over in out["over"]), out

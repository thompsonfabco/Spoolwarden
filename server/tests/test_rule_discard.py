"""A person removes one claimed or denied rule action (OD-19): on the setup page or by command; nothing runs again."""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import (alerts_cli, cli, config, events, modules, moved_store, operational_state, output,
                         rule_execution, rule_journal)
from spoolwarden.enterprise.store import conninfo
from spoolwarden.enterprise.store.repos import production_automation
from spoolwarden.plugins.print_management import assignment_rules
from spoolwarden.setup_console import alerts_tab
from spoolwarden.setup_page import Refused

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
import test_rule_dispatch as dispatch_tests
from test_hub_page_audit import _serve, hub_app  # noqa: F401 - fixture
from test_hub_presets_ui import AsHttps
from test_rule_dispatch import _effect, _fail, _rule, _save, hub  # noqa: F401 - fixture
from test_setup_page import CODE, app, client, env, helper, manager, post  # noqa: F401 - fixtures
from w2c01_lib import drive

ROOT = Path(__file__).resolve().parents[2]  # the repository, for the catalogues


def _rows():
    """(event, status) of every row, read by a journal opened anew."""
    return [(row["event_id"], row["status"]) for row in rule_journal.RuleJournal().overview()["pending"]]


def _cursor(owner):
    return owner.execute("SELECT event_id FROM ops.rule_cursor").fetchone()[0]


def _three(hub, monkeypatch):
    """A claimed, a denied and a pending row, in that order; their event numbers."""
    effect = Mock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(assignment_rules, "execute_request_recompute", effect)
    claimed = _fail()
    hub.loop.tick()
    denied = _fail(now=datetime.now(timezone.utc) - timedelta(hours=2))
    hub.loop.tick()
    pending = _fail()
    assert hub.loop.rule_journal.poll() == 1
    assert _rows() == [(claimed, "claimed"), (denied, "denied"), (pending, "pending")]
    return claimed, denied, pending, effect


def _page(journal, event_id, rule="failure"):
    """What the page's route answers for one row, and the audit lines it wrote."""
    page = SimpleNamespace(guard=lambda fn, **kw: fn, audit=Mock(), overview_cache={})
    route = {path: fn for path, fn, _method in alerts_tab.routes(page)}["/alerts/rules/discard"]
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(rule_journal=journal))))
    answer = asyncio.run(route(request, {"rule": rule, "event_id": event_id}))
    return answer, [call.args[1] for call in page.audit.call_args_list]


def _command(monkeypatch, capsys, event_id, *extra, rule="failure", root=True):
    """`alerts rules discard` as root would run it on the Hub; (exit code, standard output, standard error)."""
    with monkeypatch.context() as patch:
        if root:
            patch.setattr(alerts_cli, "_need_root", lambda tail: None)
        patch.setattr(moved_store, "_NAMED", "helper")  # root's database role is the one that deletes
        capsys.readouterr()
        code = cli.main(["alerts", "rules", "discard", str(event_id), rule, *extra])
    said = capsys.readouterr()
    return code, " ".join(said.out.split()), " ".join(said.err.split())


@pytest.mark.parametrize("by", ["page", "command"])
def test_pg_claimed_and_denied_rows_are_removed_one_by_one(hub, monkeypatch, capsys, caplog, by):
    caplog.set_level(logging.INFO)
    claimed, denied, pending, effect = _three(hub, monkeypatch)
    cursor, before = _cursor(hub.owner), len(dispatch_tests._audit_rows(hub.owner))
    left = [(claimed, "claimed"), (denied, "denied"), (pending, "pending")]
    for event in (claimed, denied):
        if by == "page":
            answer, lines = _page(hub.loop.rule_journal, event)
            assert answer == {"ok": True}
            assert lines == [f"rule entry discarded, rule failure, event {event}"]
        else:
            code, out, _err = _command(monkeypatch, capsys, event, "--yes")
            assert code == 0 and f"Discarded the entry for event {event}" in out
            assert f"rule entry discarded, rule failure, event {event}" in caplog.text
        left.pop(0)
        assert _rows() == left and _cursor(hub.owner) == cursor
    assert dispatch_tests._audit_rows(hub.owner)[before:] == ["rule_recompute:discarded"] * 2
    assert effect.call_count == 1


def test_pg_the_other_action_records_the_discard_too(hub, monkeypatch, capsys):
    _save([_rule(action="print_management.recompute_schedule", arguments={"scope": "x" * 161})])
    event = _fail()
    hub.loop.tick()
    assert _rows() == [(event, "denied")]
    assert _command(monkeypatch, capsys, event, "--yes")[0] == 0
    assert _rows() == []
    assert dispatch_tests._audit_rows(hub.owner)[-1] == "print_management.recompute_schedule:discarded"


def test_pg_a_pending_row_is_refused_by_both(hub, monkeypatch, capsys):
    event = _fail()
    assert hub.loop.rule_journal.poll() == 1
    with pytest.raises(Refused) as refused:
        _page(hub.loop.rule_journal, event)
    assert refused.value.status == 409 and "still waiting" in refused.value.message
    code, _out, err = _command(monkeypatch, capsys, event, "--yes")
    assert code == output.FAILED and "still waiting" in err
    assert _rows() == [(event, "pending")]


def _planning_meanwhile(hub, added):
    """Instead of the account switch, which sits between the command's read and its delete: the Hub plans an event."""
    @contextlib.contextmanager
    def account():
        added.append(_fail())
        assert hub.loop.rule_journal.poll() == 1
        yield
    return account


def test_pg_what_the_hub_plans_meanwhile_stays(hub, monkeypatch, capsys):
    claimed, denied, pending, _effect_mock = _three(hub, monkeypatch)
    added = []
    monkeypatch.setattr(alerts_cli, "_hub_account", _planning_meanwhile(hub, added))
    assert _command(monkeypatch, capsys, denied, "--yes")[0] == 0
    assert _rows() == [(claimed, "claimed"), (pending, "pending"), (added[0], "pending")]
    assert _cursor(hub.owner) == added[0]


def test_pg_the_hub_does_not_bring_a_discarded_row_back(hub, monkeypatch, capsys):
    claimed, denied, pending, _effect_mock = _three(hub, monkeypatch)
    journal = hub.loop.rule_journal
    held = journal._load(journal._path(), events.store().last_id())  # read before the command, saved after it
    assert _command(monkeypatch, capsys, denied, "--yes")[0] == 0
    journal._save(journal._path(), held)
    assert _rows() == [(claimed, "claimed"), (pending, "pending")]


def test_pg_a_fresh_claim_without_a_code_waits_for_the_command(hub, monkeypatch, capsys):
    event = _fail()
    assert hub.loop.rule_journal.poll() == 1
    hub.owner.execute("UPDATE ops.rule_intent SET status = 'claimed'")
    code, _out, err = _command(monkeypatch, capsys, event, "--yes")
    assert code == output.FAILED and "may still be running, try again later" in err
    assert _rows() == [(event, "claimed")]
    monkeypatch.setattr(rule_execution, "MAX_AGE", 0.0)  # its event is now older than one round
    assert _command(monkeypatch, capsys, event, "--yes")[0] == 0
    assert _rows() == []


def test_pg_the_command_without_root_removes_nothing(hub, monkeypatch, capsys):
    claimed, denied, pending, _effect_mock = _three(hub, monkeypatch)
    monkeypatch.setattr(cli.context, "_is_root", lambda: False)
    monkeypatch.setattr(cli.context, "_no_systemd", lambda: False)
    code, _out, err = _command(monkeypatch, capsys, claimed, "--yes", root=False)
    assert code == output.NEEDS_SUDO and "sudo" in err
    assert len(_rows()) == 3


def test_pg_the_command_asks_first(hub, monkeypatch, capsys):
    claimed, denied, pending, _effect_mock = _three(hub, monkeypatch)
    asked = []
    monkeypatch.setattr(output, "terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "n")
    code, out, _err = _command(monkeypatch, capsys, claimed)
    assert code == output.CANCELLED and "Nothing changed." in out
    assert "may already have run" in out + " ".join(asked)
    assert _command(monkeypatch, capsys, claimed, "--json")[0] == output.USAGE
    assert len(_rows()) == 3
    code, out, _err = _command(monkeypatch, capsys, claimed, "--yes", "--json")
    assert code == 0 and json.loads(out) == {"ok": True, "event_id": claimed, "rule": "failure"}


@pytest.mark.parametrize("by", ["page", "command"])
def test_pg_a_failed_module_audit_keeps_the_row(hub, monkeypatch, capsys, by):
    claimed, denied, pending, _effect_mock = _three(hub, monkeypatch)
    monkeypatch.setattr(production_automation, "record_schedule_recompute_audit",
                        lambda tx, **kw: {"outcome": "denied"})
    if by == "page":
        with pytest.raises(Refused) as refused:
            _page(hub.loop.rule_journal, denied)
        assert refused.value.status == 503 and "could not be recorded" in refused.value.message
    else:
        code, _out, err = _command(monkeypatch, capsys, denied, "--yes")
        assert code == output.FAILED and "could not be recorded" in err
    assert len(_rows()) == 3


@pytest.mark.parametrize("by", ["page", "command"])
def test_pg_a_switched_off_module_leaves_the_log_line(hub, monkeypatch, capsys, caplog, by):
    claimed, denied, pending, _effect_mock = _three(hub, monkeypatch)
    before = dispatch_tests._audit_rows(hub.owner)
    on = modules.enabled  # the module reads as switched off: doing that for real needs a drain first
    monkeypatch.setattr(modules, "enabled", lambda cfg: {name for name in on(cfg) if name != "print_management"})
    caplog.set_level(logging.INFO)
    if by == "page":
        assert _page(rule_journal.RuleJournal(), denied)[0] == {"ok": True}
    else:
        assert _command(monkeypatch, capsys, denied, "--yes")[0] == 0
    assert _rows() == [(claimed, "claimed"), (pending, "pending")]
    assert f"rule failure, action print_management.request_recompute, event {denied}: discarded" in caplog.text
    assert dispatch_tests._audit_rows(hub.owner) == before


def test_pg_the_same_row_discarded_twice(hub, monkeypatch, capsys):
    claimed, denied, pending, _effect_mock = _three(hub, monkeypatch)
    assert _page(hub.loop.rule_journal, denied) == ({"ok": True}, [f"rule entry discarded, rule failure, event {denied}"])
    assert _page(hub.loop.rule_journal, denied) == ({"ok": True}, [])
    assert _rows() == [(claimed, "claimed"), (pending, "pending")]
    code, _out, err = _command(monkeypatch, capsys, denied, "--yes")
    assert code == output.FAILED and "no such entry" in err


def test_pg_a_discarded_action_never_runs_again(hub, monkeypatch):
    effect = Mock(side_effect=[RuntimeError("boom"), {"outcome": "ok"}])
    monkeypatch.setattr(assignment_rules, "execute_request_recompute", effect)
    event = _fail()
    hub.loop.tick()
    assert _page(hub.loop.rule_journal, event)[0] == {"ok": True}
    hub.loop.tick()
    hub.loop.tick()
    assert effect.call_count == 1 and _rows() == [] and _effect(hub.owner) is None


def _file_queue(statuses=("claimed", "denied"), head=None):
    """A queue in the file, one row for each status; rule r0, r1, ..."""
    head = events.store().last_id() if head is None else head
    path = config.paths().state / rule_journal.FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    operational_state.write(path, {"version": 1, "cursor": head, "pending": [
        {"rule": f"r{i}", "event_id": head, "action": "print_management.request_recompute", "arguments": [],
         "status": status} for i, status in enumerate(statuses)]})
    return head, path


def test_the_command_refuses_a_file_queue_and_names_the_setup_page(env, monkeypatch, capsys):  # noqa: F811
    events.store().write("print.failed", dispatch_tests.PRINTER, dispatch_tests.HUB, {"reason": "unknown"})
    head, path = _file_queue()
    before = path.read_bytes()
    monkeypatch.setattr(alerts_cli, "_need_root", lambda tail: None)
    assert cli.main(["alerts", "rules", "discard", str(head), "r0", "--yes"]) == output.FAILED
    err = " ".join(capsys.readouterr().err.split())
    assert "setup page" in err and "Inspect rule queue" in err
    assert path.read_bytes() == before


def test_the_route_needs_the_code_and_works_on_a_file_queue(app):  # noqa: F811
    events.store().write("print.failed", dispatch_tests.PRINTER, dispatch_tests.HUB, {"reason": "unknown"})
    head, path = _file_queue()
    before, page = path.read_bytes(), client(app)
    body = {"rule": "r0", "event_id": head}
    for code in (None, "99999999"):
        assert post(page, "alerts/rules/discard", body, code=code).status_code == 403
    assert path.read_bytes() == before
    assert post(page, "alerts/rules/discard", {"rule": "r0", "event_id": str(head)}).status_code == 400
    assert post(page, "alerts/rules/discard", body, code=CODE).json() == {"ok": True}
    listed = post(page, "alerts/rules").json()["pending"]
    assert [(row["rule"], row["status"]) for row in listed] == [("r1", "denied")]


def _database_xml(folder, monkeypatch, server):
    """A database.xml of this Hub with these attributes on its <server>."""
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(folder))
    path = conninfo.database_xml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'<enterprise-database version="1"><server {server}/></enterprise-database>', encoding="utf-8")


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="the Hub's account exists on Linux only")
def test_root_keeps_its_own_ids_for_a_remote_database(tmp_path, monkeypatch):
    """The remote login's files are root's alone (etc/enterprise/db), so the Hub account could not connect."""
    _database_xml(tmp_path, monkeypatch, 'mode="remote" host="pg.example" hostaddr="192.0.2.5" port="5432" dbname="sw" '
                  'sslmode="verify-full" sslrootcert="/etc/ca.pem" auth="scram-sha-256"')
    done = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "seteuid", lambda uid: done.append(("uid", uid)))
    monkeypatch.setattr(os, "setegid", lambda gid: done.append(("gid", gid)))
    with alerts_cli._hub_account():
        assert done == []
    assert done == []


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="the Hub's account exists on Linux only")
def test_root_writes_the_module_audit_under_the_hub_account(tmp_path, monkeypatch):
    import pwd

    _database_xml(tmp_path, monkeypatch, 'mode="local"')
    done = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "getegid", lambda: 0)
    monkeypatch.setattr(os, "seteuid", lambda uid: done.append(("uid", uid)))
    monkeypatch.setattr(os, "setegid", lambda gid: done.append(("gid", gid)))
    monkeypatch.setattr(os, "setgroups", lambda groups: None)      # the groups have a test of their own
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [gid])
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=991, pw_gid=992, pw_name=name))
    with pytest.raises(RuntimeError), alerts_cli._hub_account():
        assert done == [("gid", 992), ("uid", 991)]
        raise RuntimeError("the audit failed")
    assert done[2:] == [("uid", 0), ("gid", 0)]


@pytest.mark.browser_audit
@pytest.mark.parametrize("lang", ["en", "de", "ru"])
def test_the_page_discards_by_keyboard_after_a_question(hub_app, tmp_path, monkeypatch, lang):  # noqa: F811
    monkeypatch.setenv("SPOOLWARDEN_STRINGS_DIR", str(ROOT / "strings"))
    words = json.loads((ROOT / "strings" / f"{lang}.json").read_text("utf-8"))
    for _ in range(3):
        events.store().write("print.failed", dispatch_tests.PRINTER, dispatch_tests.HUB, {"reason": "unknown"})
    _file_queue(("claimed", "denied", "pending"))
    served = AsHttps(hub_app[0])

    async def initial(scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/setup":
            headers = [(k, v) for k, v in scope["headers"] if k != b"accept-language"]
            scope = dict(scope, headers=headers + [(b"accept-language", lang.encode())])
        return await served(scope, receive, send)

    running = _serve(initial, hub_app[1])
    arm = (f'localStorage.setItem("spoolwarden.language","{lang}");'
           f'document.cookie="spoolwarden_lang={lang}; path=/";window.locale="{lang}";'
           # forced order: the unlock dialog's close event, which moves the focus to the lock chip, is held until the script
           # focuses the queue button (2 s at most), so a script that did not wait for it loses its key press to the chip
           'addEventListener("close",(e)=>{if(!e.isTrusted||!e.target.querySelector("input[name=code]"))return;'
           'e.stopImmediatePropagation();let done=false;const late=()=>{if(done)return;done=true;'
           'e.target.dispatchEvent(new Event("close"));};addEventListener("focusin",(f)=>{'
           'if(f.target.matches("[data-action=rule-queue]"))late();},true);setTimeout(late,2000);},true);')
    try:
        out = drive(running.url + "/setup", tmp_path, f"discard_{lang}", """
location.hash="#settings/alerts";
await pageUp();
await until(()=>document.documentElement.lang===window.locale,"loaded locale");
await unlockWithCode();
const group='.settings__group[data-id="alerts"] ';
const open=await until(()=>$(group+'[data-action="rule-queue"]'),"the button");
const items=()=>[...document.querySelectorAll(group+'li')];
const press=(key)=>__drive(JSON.stringify({keys:[key]}));
const dialog=()=>$("dialog[open]");
const focused=(what)=>until(()=>document.activeElement&&document.activeElement.matches(what),what);
open.focus(); press("Enter");
await until(()=>items().length===3,"the rows");
const buttons=items().map(li=>$$("button",li).map(b=>b.textContent.trim()));
press("Tab"); await focused('[data-action="rule-discard"]');
press("Enter"); await until(dialog,"the question");
const question=dialog().textContent;
await focused('dialog [data-action="cancel"]');
press("Enter"); await until(()=>!dialog(),"the question to close");
await sleep(300);
const afterNo=items().length, sent=calls("alerts/rules/discard").length;
await focused('[data-action="rule-discard"]');
press("Enter"); await until(dialog,"the question again");
await focused('dialog [data-action="cancel"]');
press("Tab"); await focused('dialog [data-action="confirm"]');
press("Enter");
await until(()=>items().length===2&&!dialog(),"the row to leave");
await focused('[data-action="rule-queue"]');
const doc=document.documentElement;
return {buttons,question,afterNo,sent,left:items().map(li=>$("span",li).textContent),wide:doc.scrollWidth-doc.clientWidth};
""", arm, width=390)
    finally:
        running.stop()
    label = words["settings_rule_discard"]
    assert out["buttons"] == [[label], [label], []]
    assert words["settings_rule_discard_ask_claimed"].split("{rule}")[1] in out["question"]
    assert out["afterNo"] == 3 and out["sent"] == 0
    assert len(out["left"]) == 2 and "r1" in out["left"][0] and "r2" in out["left"][1]
    assert out["wide"] <= 0
    assert [row["rule"] for row in rule_journal.RuleJournal().overview()["pending"]] == ["r1", "r2"]

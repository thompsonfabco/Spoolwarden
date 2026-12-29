"""Reader refusals at HTTP, settings, command and overview boundaries."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import cli, config, datastore_mode as dm, hub_view, modules, output, reader_api, reader_config, status
from spoolwarden.cli import config_menu, context
from test_setup_page import env  # noqa: F401


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(folder))
    config.save({"modules": {n: True for n in modules.MODES["server"]}, "server_name": "Workshop"})
    return config.load()


def _refuse(monkeypatch, code):
    previous = dm.guard_store

    def guard(actual, path, **kwargs):
        if actual == code:
            raise dm.DatastoreRefused("sealed_source", "/private/reader-secret")
        return previous(actual, path, **kwargs)

    monkeypatch.setattr(dm, "guard_store", guard)


def _safe_error(body):
    assert body["code"] == dm.REFUSAL_CODE
    assert body["reason"] == "sealed_source"
    assert body["action"] == dm.ACTIONS["sealed_source"]
    assert "reader-secret" not in json.dumps(body)


@pytest.mark.parametrize("code,method,path", [
    ("C17", "GET", "/reader/healthz"),
    ("C19", "GET", "/reader/config"),
    ("C19", "POST", "/reader/config/ack"),
])
def test_reader_routes_report_refusal_before_token_or_config_access(settings, monkeypatch, code, method, path):
    reader = reader_api.Reader(SimpleNamespace(kit_bridge=lambda: None), None, lan_cidrs=["192.168.1.0/24"])
    monkeypatch.setattr(reader, "_seen", lambda *args: None)
    monkeypatch.setattr(reader.tokens, "identify", lambda token: "1" if code != "C17" else pytest.fail("token read"))
    monkeypatch.setattr(reader_config, "effective", lambda tid: pytest.fail("config read"))
    monkeypatch.setattr(reader_config, "ack_command", lambda *args: pytest.fail("config write"))
    _refuse(monkeypatch, code)
    with TestClient(Starlette(routes=reader.routes()), client=("192.168.1.20", 50000)) as client:
        response = client.request(method, path, headers={"X-Auth-Token": "reader-secret"},
                                  json={"cmd": "reboot"} if method == "POST" else None)
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    _safe_error(response.json())


@pytest.mark.parametrize("late", [False, True])
def test_settings_keep_changes_and_restore_original_on_key_refusal(settings, monkeypatch, late):
    errors = []
    menu = config_menu._ConfigMenu(settings, SimpleNamespace(error=errors.append))
    proposal = {"name": "Changed", "apikey": "reader-secret"}
    menu.staged.update(proposal)
    writes = []
    save = config.save

    def persist(cfg):
        writes.append(cfg["server_name"])
        save(cfg)

    def refused_write(value):
        assert config.load()["server_name"] == "Changed"
        raise dm.DatastoreRefused("sealed_source", "/private/reader-secret")

    monkeypatch.setattr(config, "save", persist)
    monkeypatch.setattr(context, "write_key", refused_write)
    if not late:
        _refuse(monkeypatch, "S08")
    menu.save()
    assert writes == (["Changed", "Workshop"] if late else [])
    assert config.load()["server_name"] == "Workshop"
    assert menu.staged == proposal and menu.rc == output.FAILED
    assert len(errors) == 1 and "sealed_source" in errors[0] and dm.ACTIONS["sealed_source"] in errors[0]
    assert "reader-secret" not in errors[0]


@pytest.mark.parametrize("code,args", [
    ("C17", ["tag-reader", "list"]),
    ("S09", ["local-intake", "token", "--remove"]),
])
def test_reader_cli_reports_json_refusal(settings, monkeypatch, capsys, code, args):
    monkeypatch.setattr(context, "_is_root", lambda: True)
    _refuse(monkeypatch, code)
    assert cli.main(["--json", *args]) == output.FAILED
    captured = capsys.readouterr()
    _safe_error(json.loads(captured.out))
    assert "reader-secret" not in captured.err


@pytest.mark.parametrize("code", ["S08", "S09"])
def test_reader_checks_report_safe_failure(settings, monkeypatch, code):
    _refuse(monkeypatch, code)
    rows = status._key_lines(None, False) if code == "S08" else status.local_reader_rows(settings)
    failed = next(r for r in rows if r.state == status.FAIL and "sealed_source" in r.text)
    assert failed.fix == dm.ACTIONS["sealed_source"]
    assert "reader-secret" not in failed.text


@pytest.mark.parametrize("code,group", [("S08", "Label Reader"), ("C17", "Devices"), ("C18", "Devices")])
def test_hub_keeps_overview_and_explains_missing_reader_data(settings, monkeypatch, code, group):
    monkeypatch.setattr(hub_view, "checks", lambda *args: [])
    _refuse(monkeypatch, code)
    from spoolwarden import intake
    monkeypatch.setattr(intake, "reader_order", lambda cfg: ["local"])
    view = hub_view.build(settings, paired=[{"id": "42", "kind": "station", "name": "Bench"}])
    assert view["devices"][0]["name"] == "Bench"
    assert view["reader"]["engine"] == "local"
    if code == "S08":
        assert view["reader"]["key_set"] is False
    assert view["name"] == "Workshop"
    assert any(row["group"] == group and row["state"] == "look" and "sealed_source" in row["text"]
               and row["fix"] == dm.ACTIONS["sealed_source"] for row in view["checks"])
    assert "reader-secret" not in json.dumps(view)


@pytest.mark.parametrize("code,name", [("S08", "anthropic_key"), ("S09", "local_intake_token")])
def test_setup_presence_is_optional_only_for_display(settings, monkeypatch, code, name):
    from spoolwarden.setup_page import shell_html

    (config.paths().etc / name).write_text("reader-secret")
    _refuse(monkeypatch, code)
    assert shell_html._present(name) is False
    with pytest.raises(dm.DatastoreRefused):
        shell_html._present(name, strict=True)


@pytest.mark.parametrize("code", ["C17", "S08", "S09", "restricted"])
def test_setup_reader_refusal_does_not_block_settings(env, monkeypatch, code):
    from test_setup_page import Helper, client, make
    from spoolwarden.setup_page import app as setup

    cfg = config.load()
    cfg["modules"]["ai_intake"] = False
    config.save(cfg)
    page = client(make(env, Helper()))
    if code == "restricted":
        monkeypatch.setattr(setup, "enterprise_restricted", lambda *args: True)
        monkeypatch.setattr(setup, "_present", lambda *a, **k: pytest.fail("restricted secret access"))
    else:
        _refuse(monkeypatch, code)
    response = page.get("/setup/api/state")
    assert response.status_code == 200
    body = response.json()
    assert "reader-secret" not in response.text
    if code == "C17":
        assert body["readers"]["list"] == []
        assert "sealed_source" in body["readers"]["error"]
    elif code == "restricted":
        assert body["enterprise"]["restricted"]
    elif code == "S08":
        assert body["anthropic"]["set"] is False
        preview = page.get("/setup/api/modules/preview?name=ai_intake")
        assert preview.status_code == 200
        assert any("sealed_source" in note for note in preview.json()["notes"])
        assert "reader-secret" not in preview.text
    else:
        assert body["local_intake_token"]["set"] is False


@pytest.mark.parametrize("code", ["C17", "C18"])
def test_outdated_devices_does_not_count_refused_store_as_zero(settings, monkeypatch, code):
    _refuse(monkeypatch, code)
    with pytest.raises(dm.DatastoreRefused) as exc:
        status._outdated_devices()
    assert exc.value.reason == "sealed_source"


def test_revoke_rechecks_after_confirmation(settings, monkeypatch):
    from spoolwarden import reader_tokens
    from spoolwarden.cli import cmd_reader

    store = SimpleNamespace(list=lambda: [{"id": "1", "name": "Bench"}],
                            revoke=lambda tid: pytest.fail("unguarded revoke"))
    monkeypatch.setattr(reader_tokens, "TokenStore", lambda: store)
    monkeypatch.setattr(context, "_is_root", lambda: True)
    monkeypatch.setattr(context, "_confirm", lambda *a, **k: _refuse(monkeypatch, "C17"))
    with pytest.raises(dm.DatastoreRefused):
        cmd_reader.cmd_reader("revoke", ref="1")


def test_usb_rechecks_before_issuing_token(settings, monkeypatch):
    from spoolwarden import reader_tokens
    from spoolwarden.cli import reader_usb

    args = SimpleNamespace(ssid="lab", buzzer="high", name="Bench")
    rs = SimpleNamespace(secrets_h=lambda *a, **k: "")
    monkeypatch.setattr(reader_usb, "_wifi_password", lambda *a: "wifi")
    monkeypatch.setattr(reader_usb, "_confirm_usb_flash", lambda *a: _refuse(monkeypatch, "C17"))
    monkeypatch.setattr(reader_tokens, "TokenStore", lambda: pytest.fail("token access"))
    with pytest.raises(dm.DatastoreRefused):
        reader_usb._finish_usb_flash(args, rs, None, reader_tokens, None, None, None, None,
                                     "port", "base", "home", None, None, None, True)


@pytest.fixture
def local_settings(settings):
    settings["modules"]["local_intake"] = True
    config.save(settings)
    return config.load()


def test_correction_commands_and_menu_check_before_contact(local_settings, monkeypatch):
    from spoolwarden.cli import cmd_intake, intake_corrections

    _refuse(monkeypatch, "S09")
    with pytest.raises(dm.DatastoreRefused):
        intake_corrections.cmd_local_intake_corrections_list()
    with pytest.raises(dm.DatastoreRefused):
        cmd_intake.cmd_local_intake_share(status=True)
    menu = config_menu._ConfigMenu(local_settings, SimpleNamespace())
    text, warning = menu.summary("reader")
    assert warning and "sealed_source" in text and dm.ACTIONS["sealed_source"] in text
    assert "reader-secret" not in text


@pytest.mark.parametrize("refused", ["at the start", "after the review"])
def test_a_reviewed_send_checks_the_store_first_and_again_before_it_sends(local_settings, monkeypatch, refused):
    from spoolwarden import reader_corrections
    from spoolwarden.cli import intake_corrections

    calls = []
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(reader_corrections, "take_pending", lambda: calls.append("take") or (["a"], "code"))
    monkeypatch.setattr(reader_corrections, "send", lambda cfg, selection: calls.append("send") or {"sent": 1})

    def reviewed(cfg, ids, review):
        calls.append("reviewed")
        _refuse(monkeypatch, "S09")
        return [{"id": "a"}]
    monkeypatch.setattr(reader_corrections, "reviewed", reviewed)
    if refused == "at the start":
        _refuse(monkeypatch, "S09")
    with pytest.raises(dm.DatastoreRefused):
        intake_corrections.cmd_local_intake_corrections_send(pending=True)
    assert calls == ([] if refused == "at the start" else ["take", "reviewed"])


@pytest.mark.parametrize("point", ["preflight", "state", "delete_waiting", "apply"])
def test_share_change_refusal_keeps_staging_and_rolls_back(settings, monkeypatch, point):
    from contextlib import nullcontext
    from spoolwarden import share_corrections as sc

    settings["modules"]["local_intake"] = False
    config.save(settings)
    errors = []
    menu = config_menu._ConfigMenu(config.load(), SimpleNamespace(error=errors.append, suspended=nullcontext))
    proposal = {"name": "Changed", "share_corrections": False}
    menu.staged.update(proposal)
    menu._delete_waiting = point == "delete_waiting"

    def refused(*args, **kwargs):
        assert config.load()["server_name"] == "Changed"
        raise dm.DatastoreRefused("sealed_source", "/private/reader-secret")

    monkeypatch.setattr(sc, "state", lambda cfg: {"count": 0})
    if point == "preflight":
        _refuse(monkeypatch, "S09")
        monkeypatch.setattr(config, "save", lambda cfg: pytest.fail("premature save"))
    else:
        monkeypatch.setattr(sc, point, refused)
    menu.save()
    assert config.load()["server_name"] == "Workshop"
    assert menu.staged == proposal and menu.rc == output.FAILED
    assert len(errors) == 1 and "sealed_source" in errors[0] and "reader-secret" not in errors[0]


def test_health_refusal_is_not_an_outage(local_settings, monkeypatch):
    from spoolwarden import local_reader, reader_corrections, share_corrections as sc

    monkeypatch.setattr(sc.lii, "installed", lambda: True)
    fields = dm.refusal_fields(dm.DatastoreRefused("sealed_source", "/private/reader-secret"))
    monkeypatch.setattr(local_reader, "health", lambda cfg: {"ok": False, "api_version": None, **fields})
    for read in (reader_corrections._ready, sc.state, sc.actual_opt_in, sc.apply):
        with pytest.raises(dm.DatastoreRefused) as exc:
            read(local_settings)
        assert exc.value.reason == "sealed_source" and exc.value.action == fields["action"]


def test_feedback_refusal_after_health_is_a_failed_check(local_settings, monkeypatch):
    from spoolwarden import local_reader, share_corrections as sc

    def refused(cfg):
        raise dm.DatastoreRefused("sealed_source", "/private/reader-secret")

    monkeypatch.setattr(sc.lii, "installed", lambda: True)
    monkeypatch.setattr(local_reader, "health", lambda cfg: {
        "ok": True, "url": "http://localhost", "version": "1", "api_version": 1, "tiers": {},
        "degraded": False, "last_read_at": None, "capabilities": {"feedback": True},
    })
    monkeypatch.setattr(local_reader, "feedback_list", refused)
    row = next(r for r in status.local_reader_rows(local_settings) if r.key == "label-reader.share-corrections")
    assert row.state == status.FAIL and "sealed_source" in row.text
    assert row.fix == dm.ACTIONS["sealed_source"] and "reader-secret" not in row.text


def test_direct_share_off_checks_token_even_when_feature_disabled(settings, monkeypatch):
    from spoolwarden.cli import cmd_intake

    settings["modules"]["local_intake"] = False
    config.save(settings)
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(config, "save", lambda cfg: pytest.fail("saved before preflight"))
    _refuse(monkeypatch, "S09")
    with pytest.raises(dm.DatastoreRefused):
        cmd_intake.cmd_local_intake_share("off")


@pytest.mark.parametrize("point", ["health", "wait", "menu_wait"])
def test_share_refusal_rolls_back_only_before_reader_changed(local_settings, monkeypatch, point):
    from contextlib import nullcontext
    from spoolwarden import local_reader, share_corrections as sc
    from spoolwarden.cli import cmd_intake

    commands, errors, replies = [], [], []
    refused = {"ok": False, **dm.refusal_fields(dm.DatastoreRefused("sealed_source", "/private/reader-secret"))}

    def health(cfg):
        assert sc.saved(config.load())
        return refused if point == "health" else {"ok": True, "capabilities": {"feedback": True, "opt_in": False}}

    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(sc.lii, "installed", lambda: True)
    monkeypatch.setattr(local_reader, "health", health)
    monkeypatch.setattr(sc, "config_command", lambda want: ["configure", want])
    monkeypatch.setattr(sc, "restart_command", lambda: ["restart"])
    monkeypatch.setattr(sc, "default_run", lambda cmd, log: commands.append(cmd) or 0)
    monkeypatch.setattr(sc.lii, "wait_healthy", lambda cfg: refused)
    monkeypatch.setattr(output, "emit", replies.append)
    if point == "menu_wait":
        menu = config_menu._ConfigMenu(local_settings, SimpleNamespace(error=errors.append, suspended=nullcontext,
                                                                       say=lambda message: None))
        menu.staged["share_corrections"] = True
        menu.save()
        assert menu.rc == output.FAILED
        assert errors and "reader was set" in errors[0].lower() and "reader-secret" not in errors[0]
    else:
        assert cmd_intake.cmd_local_intake_share("on") == output.FAILED
        result = replies[-1]
        _safe_error(result)
        assert result["ok"] is False and result["fix"] == refused["action"]
        assert bool(result.get("changed")) == (point == "wait")
    assert commands == ([] if point == "health" else [["configure", True], ["restart"]])
    assert sc.saved(config.load()) == (point != "health")


def test_wait_healthy_returns_refusal_without_sleep(local_settings, monkeypatch):
    from spoolwarden import local_intake_install, local_reader

    refused = {"ok": False, **dm.refusal_fields(dm.DatastoreRefused("sealed_source", "/private/reader-secret"))}
    monkeypatch.setattr(local_reader, "health", lambda cfg: refused)
    result = local_intake_install.wait_healthy(local_settings, seconds=30, sleep=lambda _: pytest.fail("retry"))
    _safe_error(result)


def test_retry_does_not_record_reader_outage_for_refused_store(local_settings, monkeypatch):
    from spoolwarden import intake_history, local_reader, reader_corrections, share_queue

    monkeypatch.setattr(intake_history, "_load", lambda rid: {})
    monkeypatch.setattr(intake_history, "_photos", lambda folder: ["photo"])
    monkeypatch.setattr(share_queue, "want", lambda cfg: True)
    monkeypatch.setattr(share_queue, "_wanted", lambda record: {"entry": {}})
    monkeypatch.setattr(share_queue, "_fail", lambda *args: pytest.fail("recorded an outage"))
    refused = dm.refusal_fields(dm.DatastoreRefused("sealed_source", "/private/reader-secret"))
    monkeypatch.setattr(local_reader, "health", lambda cfg: {
        "ok": False, "capabilities": {"known_from": "none"}, **refused,
    })
    with pytest.raises(dm.DatastoreRefused) as exc:
        reader_corrections.retry("abcdef123456")
    assert exc.value.reason == "sealed_source"


@pytest.mark.parametrize("saved", [True, False])
def test_setup_reader_refusal_without_local_install(env, monkeypatch, saved):
    from test_setup_page import Helper, client, make, post
    from spoolwarden import local_intake_install, local_reader

    cfg = config.load()
    cfg["modules"]["local_intake"] = True
    cfg.setdefault("local_intake", {})["url"] = "https://reader.local:7915"
    config.save(cfg)
    page = client(make(env, Helper()))
    monkeypatch.setattr(local_intake_install, "installed", lambda: None)
    monkeypatch.setattr(local_reader, "_request", lambda *a, **k: pytest.fail("contacted the reader"))
    _refuse(monkeypatch, "S09")
    if saved:
        result = page.get("/setup/api/settings/local-intake")
    else:
        result = post(page, "settings/local-intake/test", {"url": "https://reader.local:7915", "tier": "auto"})
    assert result.status_code == 503
    _safe_error(result.json())


@pytest.mark.parametrize("menu_mode", [False, True])
def test_share_partial_deletion_reports_count_and_keeps_setting(local_settings, monkeypatch, menu_mode):
    from contextlib import nullcontext
    from spoolwarden import local_reader, share_corrections as sc
    from spoolwarden.cli import cmd_intake

    local_settings.setdefault("label_reader", {})["share_corrections"] = True
    config.save(local_settings)
    deleted, replies, errors = [], [], []

    def delete(cfg, eid):
        if eid == "b":
            raise dm.DatastoreRefused("sealed_source", "/private/reader-secret")
        deleted.append(eid)

    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(output, "emit", replies.append)
    monkeypatch.setattr(sc, "state", lambda cfg: {"count": 3})
    monkeypatch.setattr(sc, "apply", lambda *a, **k: pytest.fail("applied after refusal"))
    monkeypatch.setattr(local_reader, "feedback_list", lambda cfg: {"entries": [{"id": key} for key in "abc"]})
    monkeypatch.setattr(local_reader, "feedback_delete", delete)
    if menu_mode:
        menu = config_menu._ConfigMenu(config.load(), SimpleNamespace(error=errors.append, suspended=nullcontext))
        menu.staged["share_corrections"] = False
        menu._delete_waiting = True
        menu.save()
        assert menu.rc == output.FAILED and menu.staged["share_corrections"] is False
        message = " ".join(errors)
        assert "1 of 3 waiting corrections were deleted" in message
        assert "sealed_source" in message and "reader-secret" not in message
    else:
        assert cmd_intake.cmd_local_intake_share("off", delete_waiting=True) == output.FAILED
        result = replies[-1]
        _safe_error(result)
        assert result["deleted"] == 1 and result["waiting"] == 2 and result["changed"] is False
    assert deleted == ["a"]
    assert sc.saved(config.load())


def test_setup_partial_deletion_preserves_progress_on_refusal(env, monkeypatch):
    from test_setup_page import Helper, client, make, post
    from spoolwarden import local_reader, share_corrections as sc

    cfg = config.load()
    cfg["modules"]["local_intake"] = True
    cfg.setdefault("label_reader", {})["share_corrections"] = True
    config.save(cfg)
    deleted = []

    def delete(cfg, eid):
        if eid == "b":
            raise dm.DatastoreRefused("sealed_source", "/private/reader-secret")
        deleted.append(eid)

    monkeypatch.setattr(local_reader, "feedback_list", lambda cfg: {"entries": [{"id": key} for key in "abc"]})
    monkeypatch.setattr(local_reader, "feedback_delete", delete)
    page = client(make(env, Helper()))
    result = post(page, "settings/general", {"values": {sc.KEY: False}, "delete_waiting": True})
    assert result.status_code == 503
    assert result.headers["cache-control"] == "no-store"
    body = result.json()
    _safe_error(body)
    assert body["deleted"] == 1 and body["waiting"] == 2 and body["changed"] is False
    for key in ("message", "error"):
        assert "1 of 3 waiting corrections were deleted" in body[key]
        assert "setting was not changed" in body[key]
    assert deleted == ["a"] and sc.saved(config.load())

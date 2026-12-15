"""Reader refusals at HTTP, settings, command and overview boundaries."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import cli, config, datastore_mode as dm, hub_view, modules, output, reader_api, reader_config, status
from spoolwarden.cli import config_menu, context


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(folder))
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
    view = hub_view.build(settings, paired=[])
    assert view["name"] == "Workshop"
    assert any(row["group"] == group and row["state"] == "look" and "sealed_source" in row["text"]
               and row["fix"] == dm.ACTIONS["sealed_source"] for row in view["checks"])
    assert "reader-secret" not in json.dumps(view)

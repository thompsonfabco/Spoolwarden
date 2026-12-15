"""Preset callers distinguish an unavailable catalog from a datastore refusal."""
from __future__ import annotations

import asyncio
import json
import os

from types import SimpleNamespace

import pytest
import test_builds as tb
import test_generate as tg
from test_presets_updates import LID, env  # noqa: F401 (fixture)

from spoolwarden import cli, datastore_mode as dm, library, output
from spoolwarden.profiles import builds, index


def test_catalog_refusal_is_not_a_missing_product(monkeypatch):
    filament = {"vendor": {"name": "Sunlu"}, "id": 7}
    build = {"lines": {}, "filaments": {}}
    refusal = dm.DatastoreRefused("sealed_source")

    def refused():
        raise refusal

    monkeypatch.setattr(library, "load", refused)
    with pytest.raises(dm.DatastoreRefused) as error:
        index._line_of(filament, build)
    assert error.value is refusal
    build["filaments"]["7"] = LID
    assert index._line_of(filament, build) == LID

    def broken():
        raise ValueError("invalid library")

    monkeypatch.setattr(library, "load", broken)
    build["filaments"].clear()
    assert index._line_of(filament, build) is None


@pytest.mark.skipif(os.name == "nt", reason="Windows uses HOME without seals")
@pytest.mark.parametrize("args", [("set-parent", LID, "Generic PLA"), ("restore-deleted",)])
def test_rebuild_seal_refuses_before_changing_presets(env, capsys, args):
    tb.synced(env)
    assert builds.run_build(env, now=tg.NOW)["ok"]
    root = tb.profiles_dir()
    original = (root / "lines.xml").read_bytes()
    request = root / "rebuild-request"
    previous = request.read_bytes() if request.exists() else None
    seal = dm.seal_path(request)
    seal.write_text("cutover", encoding="utf-8")
    capsys.readouterr()
    rc = cli.main(["presets", *args, "--json"], sm_factory=lambda: env)
    reply = json.loads(capsys.readouterr().out)
    assert rc == output.FAILED and reply["ok"] is False
    assert reply["code"] == dm.REFUSAL_CODE and reply["reason"] == "sealed_source"
    assert reply["action"] and reply["fix"] == reply["action"]
    assert str(root) not in json.dumps(reply)
    assert (root / "lines.xml").read_bytes() == original
    assert not (root / "restore-deleted").exists()
    assert (request.read_bytes() if request.exists() else None) == previous


@pytest.mark.skipif(os.name == "nt", reason="Windows uses HOME without seals")
def test_shared_restore_refuses_before_leaving_a_flag(env):
    root = tb.profiles_dir()
    root.mkdir(parents=True, exist_ok=True)
    dm.seal_path(root / "rebuild-request").write_text("cutover", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as error:
        builds.restore_deleted_next()
    assert error.value.reason == "sealed_source"
    assert not (root / "restore-deleted").exists()


@pytest.fixture
def sealed_request(env):
    if os.name == "nt":
        pytest.skip("Windows uses HOME without seals")
    tb.synced(env)
    assert builds.run_build(env, now=tg.NOW)["ok"]
    root = tb.profiles_dir()
    dm.seal_path(root / "rebuild-request").write_text("cutover", encoding="utf-8")
    return root


def test_api_refuses_before_parent_or_catalog_change(env, sealed_request, monkeypatch):
    from starlette.testclient import TestClient
    from spoolwarden import config, pairing
    from spoolwarden.api import create_app

    pairing.make_cert("fkhost", [], config.paths().etc)
    client = TestClient(create_app(sm=env))
    headers = {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue().code)}
    lines = sealed_request / "lines.xml"
    original = lines.read_bytes()
    monkeypatch.setattr(library, "add_local", lambda *_: pytest.fail("catalog changed"))
    for method, route, body in (
        ("PATCH", f"/api/profiles/lines/{LID}", {"bambu_parent": "Generic PLA"}),
        ("POST", "/api/library/local", {"vendor": "Acme", "product": "PLA", "material": "PLA", "fields": {}}),
    ):
        response = client.request(method, route, headers=headers, json=body)
        assert response.status_code == 503, response.text
        assert response.json()["reason"] == "sealed_source"
        assert lines.read_bytes() == original


def test_web_preflight_before_filament_patch(env, sealed_request, monkeypatch):
    from spoolwarden.web import presets

    env.filaments.append(tg.fil(99, "PLA Blue"))
    monkeypatch.setattr(env, "patch", lambda *_: pytest.fail("filament changed"), raising=False)
    lines = sealed_request / "lines.xml"
    original = lines.read_bytes()
    for change in (lambda: presets.add_ids(env, LID, [99]),
                   lambda: presets.add_line(env, "PLA Blue", "SUNLU", [99], "", "Generic PLA")):
        with pytest.raises(dm.DatastoreRefused):
            change()
        assert lines.read_bytes() == original


def test_catalog_commands_refuse_before_mutation(sealed_request, monkeypatch, capsys):
    from spoolwarden.cli import cmd_catalog_presets as commands
    from spoolwarden.setup_console import library_tab

    entry = sealed_request / "new.json"
    entry.write_text('{"vendor":"Acme","product":"PLA","material":"PLA","fields":{}}', encoding="utf-8")

    def forbidden(*args, **kwargs):
        pytest.fail("catalog mutation before preflight")

    for name in ("add_local", "add_local_form", "remove_local", "rollback", "update"):
        monkeypatch.setattr(library, name, forbidden)
    capsys.readouterr()
    assert commands.cmd_library_add(str(entry)) == output.FAILED
    assert commands.cmd_library_update(scheduled=False) == output.FAILED
    assert commands.cmd_library_rollback(yes=True) == output.FAILED
    assert "Added Acme" not in capsys.readouterr().out
    page = SimpleNamespace(guard=lambda fn, **kw: fn)
    request = SimpleNamespace(path_params={"id": "acme--pla"})
    for path, handler, method in library_tab.routes(page):
        if method == "POST":
            with pytest.raises(dm.DatastoreRefused):
                asyncio.run(handler(request, {"entry": entry.read_text(encoding="utf-8")}))


def test_klipper_preset_refusal_is_not_an_optional_miss(env, monkeypatch, caplog):
    from spoolwarden.bridge.klipper import loads

    err = dm.DatastoreRefused("sealed_source", "/private/catalog")

    def refuse(*args, **kwargs):
        raise err

    monkeypatch.setattr(loads.profiles, "preset_for", refuse)
    family = SimpleNamespace(model=lambda pid: (SimpleNamespace(key="SV08"), None, None),
                             _nozzle=lambda pid: (0.4, False))
    with pytest.raises(dm.DatastoreRefused) as caught:
        loads.LoadsMixin._preset(family, {"id": 99}, "S1")
    assert caught.value is err
    assert err.detail not in caplog.text


def test_check_rows_preserve_recovery_without_paths(env, monkeypatch):
    from spoolwarden import config, hub_view, status

    err = dm.DatastoreRefused("sealed_source", "/private/catalog", action="Recover the catalog.")

    def refuse(*args, **kwargs):
        raise err

    monkeypatch.setattr(library, "status", refuse)
    monkeypatch.setattr(builds, "status", refuse)
    rows = list(status.profile_rows())
    assert len(rows) == 2
    for row in rows:
        assert row.state == status.FAIL and row.fix == err.action
        assert err.reason in row.text and err.detail not in row.text
    monkeypatch.setattr(status, "collect", lambda *_: rows)
    overview = hub_view.checks(config.load())
    assert len(overview) == 2
    assert all(row["fix"] == err.action and err.reason in row["text"] for row in overview)
    assert err.detail not in json.dumps(overview)


@pytest.mark.skipif(os.name == "nt", reason="Windows uses HOME without seals")
def test_cached_manifest_rechecks_stamp_seal(env):
    tb.synced(env)
    stamp = builds.run_build(env, now=tg.NOW)["stamp"]
    cached = index._build()
    assert cached is not None and index._build() is cached
    dm.seal_path(tb.profiles_dir() / "builds" / stamp).write_text("cutover", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as caught:
        index._build()
    assert caught.value.reason == "sealed_source"


@pytest.mark.skipif(os.name == "nt", reason="Windows uses HOME without seals")
def test_parent_patch_checks_counts_before_commit(env):
    from starlette.testclient import TestClient
    from spoolwarden import config, pairing
    from spoolwarden.api import create_app

    tb.synced(env)
    stamp = builds.run_build(env, now=tg.NOW)["stamp"]
    root = tb.profiles_dir()
    lines = root / "lines.xml"
    request = root / "rebuild-request"
    original = lines.read_bytes()
    previous = request.read_bytes() if request.exists() else None
    pairing.make_cert("fkhost", [], config.paths().etc)
    client = TestClient(create_app(sm=env))
    headers = {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue().code)}
    dm.seal_path(root / "builds" / stamp).write_text("cutover", encoding="utf-8")
    response = client.patch(f"/api/profiles/lines/{LID}", headers=headers, json={"bambu_parent": "Generic PLA"})
    assert response.status_code == 503, response.text
    assert response.json()["reason"] == "sealed_source"
    assert lines.read_bytes() == original
    assert (request.read_bytes() if request.exists() else None) == previous


@pytest.mark.parametrize("command", ["add", "update", "rollback"])
def test_catalog_json_preserves_rebuild_refusal(env, sealed_request, command, capsys, monkeypatch):
    entry = sealed_request / "entry.json"
    entry.write_text('{"vendor":"Acme","product":"PLA","material":"PLA","fields":{}}', encoding="utf-8")
    args = {"add": [str(entry)], "update": [], "rollback": ["--yes"]}

    def forbidden(*args, **kwargs):
        pytest.fail("catalog mutation before rebuild preflight")

    monkeypatch.setattr(library, {"add": "add_local"}.get(command, command), forbidden)
    capsys.readouterr()
    rc = cli.main(["catalog", command, *args[command], "--json"], sm_factory=lambda: env)
    reply = json.loads(capsys.readouterr().out)
    assert rc == output.FAILED and reply["ok"] is False
    assert reply["reason"] == "sealed_source" and reply["code"] == dm.REFUSAL_CODE
    assert reply["mode"] == dm.HOME and reply["message"] == dm.REASONS["sealed_source"]
    assert reply["message"] in reply["error"]
    assert reply["fix"] == reply["action"] == dm.ACTIONS["sealed_source"]
    assert str(sealed_request) not in json.dumps(reply)

"""Cutover boundaries in connector status, denied phone requests and server setup."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import cli, config, datastore_mode as dm, status
from spoolwarden.apply import executor

pytestmark = pytest.mark.datastore_record  # Tests supply their own authority record.


@pytest.fixture
def hub(tmp_path, monkeypatch):
    for name in ("ETC", "WEB_STATE"):
        monkeypatch.setenv("SPOOLWARDEN_" + name, str(tmp_path / name))
        (tmp_path / name).mkdir()
    record = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: record)
    record.write_bytes(dm.render(dm.Record(dm.HOME)))
    dm.forget_cache()
    yield record
    dm.forget_cache()


def _seal(path):
    dm.seal_path(path).write_text("sealed", encoding="utf-8")


@pytest.mark.parametrize("case", ["xml", "json", "late", "allowed"])
def test_connector_status_checks_canonical_seal(hub, monkeypatch, case):
    if case != "allowed" and dm.windows():
        pytest.skip("Windows always uses HOME")
    old = config.paths().web / "oauth.json"
    xml = old.with_suffix(".xml")
    old.write_text('{"clients":{"old":{}}}', encoding="utf-8")
    if case == "xml":
        xml.write_bytes(b"unreadable")
    if case in ("xml", "json"):
        _seal(xml)
    read_bytes, read_text = Path.read_bytes, Path.read_text
    reads = []

    def read(path, *args, **kwargs):
        if path == xml:
            reads.append("xml")
            if case == "late":
                _seal(xml)
        return read_bytes(path, *args, **kwargs)

    def legacy(path, *args, **kwargs):
        if path == old:
            reads.append("json")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(Path, "read_text", legacy)
    monkeypatch.setattr(cli, "_web_health", lambda port: (True, ""))
    monkeypatch.setattr(status.modules, "enabled", lambda cfg: {"web"})
    row = next(r for r in status.web_rows(config.DEFAULTS) if r.key == "web.connectors")
    if case == "allowed":
        assert reads == ["xml", "json"]
        assert "1 registered" in row.text
    else:
        assert reads == (["xml"] if case == "late" else [])
        assert row.state == status.FAIL and "sealed_source" in row.text
        assert row.fix == dm.ACTIONS["sealed_source"]


@pytest.mark.parametrize("failure", ["direct", "wrapped", "ordinary"])
def test_intake_denied_event_errors(hub, monkeypatch, failure):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden.web.intake import IntakeApp, state

    ia = IntakeApp(SimpleNamespace(cfg=lambda: config.DEFAULTS), public_url=None, lan_cidrs=[])
    monkeypatch.setattr(ia, "_lan", lambda request: True)
    monkeypatch.setattr(ia, "_public_policy", lambda: SimpleNamespace(toggles_on={"multiuser_login"}))
    monkeypatch.setattr(ia, "_session_user", lambda request: {"id": "1", "username": "test"})
    monkeypatch.setattr(ia, "_rbac_denied", lambda *_: True)
    events = []

    def emit(kind, *args, **kwargs):
        events.append(kind)
        if failure == "ordinary":
            raise OSError("offline")
        refusal = dm.DatastoreRefused("sealed_source", "private-path")
        if failure == "wrapped":
            error = RuntimeError("write failed")
            error.status = 503
            error.body = dm.refusal_fields(refusal)
            raise error
        raise refusal

    async def forbidden(request):
        pytest.fail("denied request reached endpoint")

    monkeypatch.setattr(state.event_sink, "emit", emit)
    path = "/intake/api/hub"
    with TestClient(Starlette(routes=[Route(path, ia.api(forbidden))])) as client:
        response = client.get(path)
    assert events == ["auth.denied"]
    if failure == "ordinary":
        assert response.status_code == 403 and response.json()["error"] == "forbidden"
    else:
        assert response.status_code == 503 and response.json()["code"] == dm.REFUSAL_CODE
        assert response.json()["reason"] == "sealed_source"
        assert response.headers["cache-control"] == "no-store"
        assert "private-path" not in response.text


@pytest.mark.parametrize("case", ["probe", "prompt", "ownership", "enterprise", "home"])
def test_setup_key_boundaries(hub, monkeypatch, case):
    if case != "home" and dm.windows():
        pytest.skip("Windows always uses HOME")
    key = config.paths().etc / cli.KEY_FILE
    if case != "prompt":
        key.write_text("fixture", encoding="utf-8")
    if case == "probe":
        _seal(key)
    if case == "enterprise":
        hub.write_bytes(dm.render(dm.Record(dm.ENTERPRISE_PG, database_name="kit", system_identifier="123",
                                            cutover_id="c-1", epoch=7)))
        dm.forget_cache()
    owned, prompts, probes = [], [], []
    stat, exists = Path.stat, Path.exists

    def probe(path, *args, **kwargs):
        if path == key:
            probes.append(path)
        return stat(path, *args, **kwargs)

    def check_exists(path, *args, **kwargs):
        result = exists(path, *args, **kwargs)
        if path == key:
            probes.append(path)
            if case == "ownership":
                _seal(key)
        return result

    def ask(prompt):
        prompts.append(prompt)
        _seal(key)
        return ""

    class SetupContinued(Exception):
        pass

    def stop(*args):
        raise SetupContinued

    monkeypatch.setattr(executor, "_raw_config", lambda: {"server_name": "test"})
    monkeypatch.setattr(executor, "_can_ask", lambda: True)
    monkeypatch.setattr(executor, "_guided", lambda: False)
    monkeypatch.setattr(executor.secret_input, "ask", ask)
    monkeypatch.setattr(executor, "_own_by_table", lambda ex, path: owned.append(path))
    monkeypatch.setattr(executor, "_make_demo_lock", stop)
    monkeypatch.setattr(Path, "stat", probe)
    monkeypatch.setattr(Path, "exists", check_exists)
    if case in ("enterprise", "home"):
        with pytest.raises(SetupContinued):
            executor._server_setup(None, "key")
        assert (key in owned) == (case == "home")
    else:
        with pytest.raises(dm.DatastoreRefused) as caught:
            executor._server_setup(None, "" if case == "ownership" else "key")
        assert caught.value.reason == "sealed_source" and "S08" in caught.value.detail
        assert key not in owned
    if case in ("probe", "enterprise"):
        assert not probes
    assert bool(prompts) == (case == "prompt")

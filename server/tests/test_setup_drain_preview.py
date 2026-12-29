"""The preview of turning Print management off names the drain step that is left, by the same check as the save."""
from __future__ import annotations

from uuid import uuid4

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import cli, config, modules, setup_code
from spoolwarden.cli import context
from spoolwarden.enterprise.store import handles
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.helper import ops_system
from spoolwarden.plugins.print_management import admission_anchor
from test_enterprise_c2_c_login import ORIGIN, _setup_client
from test_print_management_admission_anchor import host  # noqa: F401
from test_print_management_feature import _cfg
from test_setup_page import CODE
from test_w00_drain_authority import _persisted


@pytest.fixture
def hub(host, pg_store, pg_role_conn, monkeypatch, tmp_path):  # noqa: F811
    """(page client, owner connection, recorded applies) of a Hub that has Print management on and one open work item."""
    owner = pg_role_conn("sw_owner", autocommit=True)
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setenv("SPOOLWARDEN_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("SPOOLWARDEN_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    starts = []
    monkeypatch.setattr(ops_system._jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(ops_system._jobs, "_start_apply", lambda **kw: starts.append(kw))
    monkeypatch.setattr(ops_system, "_emit_settings_changed", lambda **kw: None)
    monkeypatch.setattr(config, "_audit_module_off", lambda cfg: None)
    config.save(dict(_cfg(), **NATIVE))
    with owner.transaction(), owner.cursor() as cur:
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)
    owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision) "
                  "VALUES ('fixture','owner',0,1)")
    owner.execute("INSERT INTO production.work_guard VALUES (%s,'fixture','uncertain')", (uuid4(),))
    setup_code.write(CODE)
    with _setup_client() as client:
        yield client, owner, starts


def _preview(client, name="print_management"):
    before = _persisted()
    reply = client.get(f"/setup/api/modules/preview?name={name}")
    assert reply.status_code == 200 and reply.json()["on"] is False and _persisted() == before
    return reply.json()


def _turn_off(client):
    return client.post("/setup/api/modules", headers=ORIGIN, json={"name": "print_management", "on": False, "code": CODE})


def test_the_preview_follows_the_drain_to_its_end(hub, monkeypatch):
    client, owner, starts = hub
    for name in ("print_management", "enterprise"):         # Enterprise takes Print management along
        needed = _preview(client, name)
        assert needed["code"] == "print_drain_needed" and "print-management drain" in needed["refused"]
        assert "print_management" in needed["after"]
    assert _turn_off(client).status_code == 409

    assert cli.main(["print-management", "drain"]) == 0
    pending = _preview(client)
    assert pending["code"] == "print_drain_pending" and "unresolved" in pending["refused"]
    assert _turn_off(client).status_code == 409 and not starts

    with monkeypatch.context() as outage:                   # no verdict is no refusal: the save asks again
        def offline(self):
            raise StoreUnavailable("offline")

        outage.setattr(handles.ReadHandle, "production_drain_clear", offline)
        unknown = _preview(client)
        assert unknown["refused"] is None and unknown["drain"] == "unknown"
        assert _turn_off(client).status_code == 409 and not starts

    assert owner.execute("DELETE FROM production.work_guard").rowcount == 1
    cleared = _preview(client)
    assert cleared["refused"] is None and "drain" not in cleared and "print_management" not in cleared["after"]
    done = _turn_off(client)
    assert done.status_code == 200 and done.json()["changed"] and starts == [{"checked": True}]
    assert "print_management" not in modules.enabled(config.load())

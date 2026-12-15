"""DB-01-T02 T02-5 G14: print management artifact store (O40, O41a) and webhooks (O42, O43) are guarded by
datastore_mode; refused modes create nothing and propagate DatastoreRefused through the API handlers."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
import hashlib
import json
import os
from types import SimpleNamespace
import uuid

import pytest

from spoolwarden import config
from spoolwarden import datastore_mode as dm
from spoolwarden.api import middleware
from spoolwarden.plugins.print_management import (
    artifact_store,
    dispatch,
    private_api,
    service,
    upload_api,
    webhooks,
    webhooks_api,
)
from spoolwarden.plugins.print_management.companion import auth as companion_auth

pytestmark = pytest.mark.datastore_record  # these tests write their own record (plan 4.9 opt-out)
posix_only = pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")  # mark

_FIELDS = {  # valid record fields per mode used across parametrized tests
    dm.HOME: {},
    dm.LEGACY_SPLIT: {},
    dm.MIGRATING: {"earlier_mode": dm.HOME, "generation": 2},
    dm.ENTERPRISE_PG: {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"},
    dm.RECOVERY_REQUIRED: {"reason": "cutover_row", "generation": 2},
}
_REFUSED_MODES = [  # (mode, expected reason) tuples for refused-mode tests
    (dm.RECOVERY_REQUIRED, "cutover_row"),
    (dm.ENTERPRISE_PG, "sealed_source"),
    (dm.MIGRATING, "migrating"),
]


@pytest.fixture
def rec(tmp_path, monkeypatch):
    """Point datastore_mode and config.paths().state at tmp_path; returns a writer: rec(mode)."""
    authority = tmp_path / "authority"
    authority.mkdir()
    record = authority / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: record)
    paths = config.Paths(
        etc=tmp_path / "etc",
        state=tmp_path / "state",
        backups=tmp_path / "backups",
        opt=tmp_path / "opt",
        web=tmp_path / "web",
    )
    monkeypatch.setattr(config, "paths", lambda: paths)
    dm.forget_cache()

    def write(mode: str) -> None:
        record.write_bytes(dm.render(dm.Record(mode=mode, **_FIELDS[mode])))
        dm.forget_cache()

    yield write
    dm.forget_cache()


@posix_only
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_artifact_directories_open_in_home_and_legacy_split(rec, mode):
    rec(mode)
    quarantine, objects = artifact_store._directories()
    assert quarantine.is_dir() and objects.is_dir()


@posix_only
@pytest.mark.parametrize("mode,reason", _REFUSED_MODES)
def test_artifact_directories_refused_creates_nothing(rec, mode, reason):
    rec(mode)
    with pytest.raises(dm.DatastoreRefused) as exc_info:
        artifact_store._directories()
    assert exc_info.value.reason == reason
    assert exc_info.value.action
    assert "O40" in exc_info.value.detail
    assert not config.paths().state.exists()


@posix_only
@pytest.mark.parametrize("mode,reason", _REFUSED_MODES)
def test_artifact_direct_sites_refuse(rec, mode, reason, monkeypatch):
    rec(dm.HOME)
    quarantine, objects = artifact_store._directories()
    uid = uuid.uuid4()
    scratch = quarantine / str(uid)
    scratch.write_bytes(b"gcode")

    rec(mode)

    monkeypatch.setattr(config, "load", lambda: {})
    monkeypatch.setattr(service, "capability_enabled", lambda *_a, **_kw: True)
    monkeypatch.setattr(service, "require_capability", lambda *_a, **_kw: None)
    with pytest.raises(dm.DatastoreRefused) as exc_sweep:
        artifact_store.sweep_expired()
    assert exc_sweep.value.reason == reason and exc_sweep.value.action

    with pytest.raises(dm.DatastoreRefused) as exc_reap:
        artifact_store._reap_one(uid, quarantine, objects, locked=True)
    assert exc_reap.value.reason == reason and "O41a" in exc_reap.value.detail

    monkeypatch.setattr(artifact_store.uploads, "guard", lambda *_a, **_kw: True)
    digest = hashlib.sha256(b"gcode").hexdigest()
    with scratch.open("rb") as stream:
        with pytest.raises(dm.DatastoreRefused) as exc_pub:
            artifact_store._publish(None, uid, scratch, objects, digest, stream)
        assert exc_pub.value.reason == reason and "O40" in exc_pub.value.detail

    row = {"byte_length": 5, "digest": digest, "filename": "part.gcode", "received": 5}
    monkeypatch.setattr(artifact_store, "_write_tx", lambda *_a, **_kw: (None, row, quarantine, objects, scratch))
    with pytest.raises(dm.DatastoreRefused) as exc_fin:
        artifact_store.finalize(("tok", 1), uid)
    assert exc_fin.value.reason == reason and "O41a" in exc_fin.value.detail


@posix_only
def test_sealed_artifact_stores_refuse_in_home(rec):
    rec(dm.HOME)
    quarantine, objects = artifact_store._directories()
    dm.seal_path(objects).write_text("c1", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as exc_obj:
        artifact_store._directories()
    assert exc_obj.value.reason == "sealed_source" and "O40" in exc_obj.value.detail

    dm.seal_path(objects).unlink()
    dm.seal_path(quarantine).write_text("c1", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as exc_q:
        artifact_store._directories()
    assert exc_q.value.reason == "sealed_source" and "O41a" in exc_q.value.detail


@posix_only
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_webhooks_open_in_home_and_legacy_split(rec, mode, monkeypatch):
    rec(mode)
    monkeypatch.setattr(webhooks, "validate_destination_url", lambda url, **_kw: url)
    assert webhooks._load_state()["subscriptions"] == {}
    assert webhooks.list_subscriptions("owner-1") == []
    sub = webhooks.create_subscription(
        owner_id="owner-1",
        url="https://hooks.example.com/events",
        event_kinds=["job.held"],
    )
    assert sub["owner_id"] == "owner-1"
    assert webhooks._store_path().is_file()
    assert webhooks._key_path().is_file()
    assert len(webhooks._load_or_create_key()) == 32


@posix_only
@pytest.mark.parametrize("mode,reason", _REFUSED_MODES)
def test_webhooks_refused_creates_nothing_and_keeps_reason(rec, mode, reason, monkeypatch):
    rec(mode)
    monkeypatch.setattr(webhooks, "validate_destination_url", lambda url, **_kw: url)

    for call in (
        webhooks._load_state,
        lambda: webhooks._save_state(webhooks._default_state()),
        lambda: webhooks.list_subscriptions("owner-1"),
        lambda: webhooks.create_subscription(
            owner_id="owner-1",
            url="https://hooks.example.com/events",
            event_kinds=["job.held"],
        ),
    ):
        with pytest.raises(dm.DatastoreRefused) as exc_info:
            call()
        assert exc_info.value.reason == reason
        assert exc_info.value.action
        assert "O42" in exc_info.value.detail

    with pytest.raises(dm.DatastoreRefused) as exc_key:
        webhooks._load_or_create_key()
    assert exc_key.value.reason == reason
    assert exc_key.value.action
    assert "O43" in exc_key.value.detail

    assert not webhooks._store_path().exists()
    assert not webhooks._key_path().exists()
    assert not config.paths().state.exists()


@posix_only
def test_sealed_webhooks_refuse_in_home(rec):
    rec(dm.HOME)
    webhooks._save_state(webhooks._default_state())
    webhooks._load_or_create_key()

    dm.seal_path(webhooks._store_path()).write_text("c1", encoding="utf-8")
    for call in (webhooks._load_state, lambda: webhooks.list_subscriptions("owner-1")):
        with pytest.raises(dm.DatastoreRefused) as exc_state:
            call()
        assert exc_state.value.reason == "sealed_source" and "O42" in exc_state.value.detail

    dm.seal_path(webhooks._key_path()).write_text("c1", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused) as exc_key:
        webhooks._load_or_create_key()
    assert exc_key.value.reason == "sealed_source" and "O43" in exc_key.value.detail


@posix_only
def test_api_handlers_do_not_swallow_datastore_refused(rec, monkeypatch):
    rec(dm.RECOVERY_REQUIRED)
    proof = companion_auth.PrincipalProof(
        token_hash=b"0" * 32,
        principal_kind="user",
        principal_id="u1",
        owner_id="u1",
        client_ip="127.0.0.1",
        mtls_verified=False,
    )

    monkeypatch.setattr(upload_api.companion_auth, "proof", lambda _req: proof)
    monkeypatch.setattr(upload_api.service, "require_capability", lambda *_a, **_kw: None)
    monkeypatch.setattr(upload_api.http_body, "SMALL_JSON_CAP", 1024)

    async def fake_read_json(_req, _cap):
        return {"size": 10, "sha256": "a" * 64, "filename": "part.gcode"}

    monkeypatch.setattr(upload_api.http_body, "read_json_object", fake_read_json)
    monkeypatch.setattr(artifact_store, "_write_tx", lambda *_a, **_kw: None)
    upload_req = SimpleNamespace(path_params={}, method="POST")
    with pytest.raises(dm.DatastoreRefused) as exc_up:
        asyncio.run(upload_api.handle(upload_req))
    assert exc_up.value.reason == "cutover_row" and exc_up.value.action

    monkeypatch.setattr(webhooks_api.service, "capability_configured", lambda *_a, **_kw: True)
    monkeypatch.setattr(webhooks_api.service, "require_capability", lambda *_a, **_kw: None)
    monkeypatch.setattr(webhooks_api.companion_auth, "proof", lambda _req: proof)
    monkeypatch.setattr(
        webhooks_api.companion_auth,
        "scoped_tx",
        lambda _p, *, callback, **_kw: callback(None, {"owner_id": "u1"}),
    )
    wh_req = SimpleNamespace(method="GET", url=SimpleNamespace(path="/api/production/v1/webhooks"), path_params={})
    with pytest.raises(dm.DatastoreRefused) as exc_wh:
        asyncio.run(webhooks_api.handle(wh_req))
    assert exc_wh.value.reason == "cutover_row" and exc_wh.value.action


@posix_only
@pytest.mark.parametrize("mode,reason", _REFUSED_MODES)
def test_middleware_maps_datastore_refused_to_503_json(rec, mode, reason, monkeypatch):
    rec(mode)

    @middleware._handle
    async def refused_endpoint(_request):
        artifact_store._directories()

    req = SimpleNamespace(
        method="POST",
        scope={"path": "/api/production/v1/uploads"},
        state=SimpleNamespace(principal=None),
    )
    monkeypatch.setattr(middleware, "_emit_store_refusal", lambda *_a, **_kw: None)
    resp = asyncio.run(refused_endpoint(req))
    assert resp.status_code == 503
    payload = json.loads(resp.body.decode("utf-8"))
    assert payload["error"] == "datastore_refused"
    assert payload["reason"] == reason
    assert payload["mode"] == mode
    assert payload["action"]

    direct = middleware._to_response(dm.DatastoreRefused(reason, mode=mode))
    assert direct.status_code == 503
    direct_payload = json.loads(direct.body.decode("utf-8"))
    assert direct_payload["error"] == "datastore_refused"
    assert direct_payload["reason"] == reason
    assert direct_payload["mode"] == mode
    assert direct_payload["action"]


@posix_only
def test_private_api_download_refuses_before_open_artifact_and_propagates(rec, monkeypatch):
    rec(dm.RECOVERY_REQUIRED)
    monkeypatch.setattr(private_api.service, "require_capability", lambda *_a, **_kw: None)
    open_calls = []
    monkeypatch.setattr(private_api.production, "open_artifact", lambda *_a, **_kw: open_calls.append(1))
    monkeypatch.setattr(
        private_api.store,
        "get",
        lambda *_a, **_kw: SimpleNamespace(write=SimpleNamespace(user=lambda *_a2, **_kw2: nullcontext((None, {})))),
    )

    with pytest.raises(dm.DatastoreRefused) as exc_dl:
        private_api._download(("tok", 1), uuid.uuid4())
    assert exc_dl.value.reason == "cutover_row" and "O40" in exc_dl.value.detail
    assert open_calls == []

    aid = uuid.uuid4()
    req = SimpleNamespace(
        headers={"authorization": "Bearer tok"},
        url=SimpleNamespace(path=f"/api/production/v1/artifacts/{aid}/download"),
        path_params={"id": str(aid)},
        query_params={},
    )
    monkeypatch.setattr(private_api, "_proof", lambda _req: ("tok", 1))
    with pytest.raises(dm.DatastoreRefused) as exc_read:
        private_api._read(req)
    assert exc_read.value.reason == "cutover_row" and "O40" in exc_read.value.detail


@posix_only
def test_dispatch_open_artifact_and_execute_command_do_not_become_uncertain(rec, monkeypatch):
    rec(dm.RECOVERY_REQUIRED)
    digest = "a" * 64

    with pytest.raises(dm.DatastoreRefused) as exc_open:
        dispatch._open_artifact(digest, 5)
    assert exc_open.value.reason == "cutover_row" and "O40" in exc_open.value.detail

    claim = {
        "outcome": "claimed",
        "printer_id": "p1",
        "attempt_id": str(uuid.uuid4()),
        "action": "stage",
        "lease_generation": 1,
        "artifact_digest": digest,
        "byte_count": 5,
        "configuration_digest": "b" * 64,
        "configuration_revision": 1,
    }
    admit_calls = []
    recorded_outcomes = []
    monkeypatch.setattr(dispatch, "_read_epoch", lambda: 1)
    monkeypatch.setattr(dispatch.service, "require_capability", lambda *_a, **_kw: None)
    monkeypatch.setattr(dispatch.control_gate, "acquire_printer", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr(dispatch.production_dispatch, "claim", lambda *_a, **_kw: claim)
    monkeypatch.setattr(dispatch.production_dispatch, "release_lease", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        dispatch.production_dispatch,
        "admit_send",
        lambda *_a, **_kw: admit_calls.append(1) or {"outcome": "admitted"},
    )
    monkeypatch.setattr(
        dispatch.production_dispatch,
        "record_outcome",
        lambda _tx, _cid, _gen, _wid, state, _detail: recorded_outcomes.append(state) or {"outcome": state},
    )
    monkeypatch.setattr(
        dispatch.store,
        "get",
        lambda *_a, **_kw: SimpleNamespace(write=SimpleNamespace(task=lambda *_a2, **_kw2: nullcontext(None))),
    )
    fake_port = SimpleNamespace(inspect_preflight=lambda *_a, **_kw: {"configuration_digest": "b" * 64})
    printers = SimpleNamespace(production_dispatch_port=lambda _pid: fake_port)

    with pytest.raises(dm.DatastoreRefused) as exc_cmd:
        dispatch.execute_command(printers, uuid.uuid4(), worker_id="w1")
    assert exc_cmd.value.reason == "cutover_row" and "O40" in exc_cmd.value.detail
    assert admit_calls == []
    assert recorded_outcomes == []

    rec(dm.HOME)
    quarantine, objects = artifact_store._directories()
    fake_port_refuse = SimpleNamespace(
        inspect_preflight=lambda *_a, **_kw: {"configuration_digest": "b" * 64},
        stage=lambda *_a, **_kw: None,
    )
    printers_refuse = SimpleNamespace(production_dispatch_port=lambda _pid: fake_port_refuse)
    dm.seal_path(objects).write_text("c1", encoding="utf-8")
    # Bypass pre-admit guard only to prove the post-admit except block re-raises DatastoreRefused instead of "uncertain".
    monkeypatch.setattr(dispatch, "guard_store", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        dispatch,
        "_execute_port_io",
        lambda *_a, **_kw: (_ for _ in ()).throw(dm.DatastoreRefused("sealed_source", mode=dm.HOME)),
    )
    with pytest.raises(dm.DatastoreRefused) as exc_post:
        dispatch.execute_command(printers_refuse, uuid.uuid4(), worker_id="w1")
    assert exc_post.value.reason == "sealed_source"
    assert recorded_outcomes == []
    assert quarantine.is_dir()


@posix_only
def test_webhooks_send_one_with_default_sender_propagates_datastore_refused(rec):
    rec(dm.HOME)
    sealed_secret = webhooks._seal_secret("whsec_test", "sub-1")
    dm.seal_path(webhooks._store_path()).write_text("c1", encoding="utf-8")
    sub = {"id": "sub-1", "url": "https://hooks.example.com/events", "secret_sealed": sealed_secret}
    rec_item = {"body": "{}", "delivery_id": "del-1", "idempotency_key": "idem-1"}

    with pytest.raises(dm.DatastoreRefused) as exc_send:
        webhooks._send_one(sub, rec_item, ["hooks.example.com"], webhooks._default_sender, 1000.0)
    assert exc_send.value.reason == "sealed_source" and "O42" in exc_send.value.detail


@posix_only
def test_artifact_append_cancel_and_create_reserve_refuse(rec, monkeypatch):
    rec(dm.HOME)
    quarantine, _objects = artifact_store._directories()
    uid = uuid.uuid4()
    scratch = quarantine / str(uid)
    scratch.write_bytes(b"hello")

    dm.seal_path(quarantine).write_text("c1", encoding="utf-8")

    monkeypatch.setattr(
        artifact_store,
        "_write_tx",
        lambda _proof, cb, **_kw: cb(None),
    )
    monkeypatch.setattr(
        artifact_store,
        "_locked",
        lambda _tx, _uid: {"state": "open", "received": 0, "byte_length": 10},
    )
    with pytest.raises(dm.DatastoreRefused) as exc_app:
        artifact_store.append(("tok", 1), uid, offset=0, data=b"abc")
    assert exc_app.value.reason == "sealed_source" and "O41a" in exc_app.value.detail

    cancel_calls = []
    monkeypatch.setattr(artifact_store.uploads, "cancel", lambda *_a, **_kw: cancel_calls.append(1) or True)
    with pytest.raises(dm.DatastoreRefused) as exc_can:
        artifact_store.cancel(("tok", 1), uid)
    assert exc_can.value.reason == "sealed_source" and "O41a" in exc_can.value.detail
    assert cancel_calls == []

    dm.seal_path(quarantine).unlink()
    monkeypatch.setattr(artifact_store.uploads, "guard", lambda *_a, **_kw: True)
    monkeypatch.setattr(artifact_store, "_sweep", lambda *_a, **_kw: None)

    def _write_tx_seal_before_reserve(_proof, cb, **_kw):
        if cb.__name__ == "_reserve":
            dm.seal_path(quarantine).write_text("c1", encoding="utf-8")
        return cb(None)

    monkeypatch.setattr(artifact_store, "_write_tx", _write_tx_seal_before_reserve)
    reserve_calls = []
    monkeypatch.setattr(
        artifact_store.uploads,
        "reserve",
        lambda *_a, **_kw: reserve_calls.append(1) or ("ok", uid),
    )
    with pytest.raises(dm.DatastoreRefused) as exc_res:
        artifact_store.create(("tok", 1), size=10, sha256="a" * 64, filename="part.gcode")
    assert exc_res.value.reason == "sealed_source" and "O41a" in exc_res.value.detail
    assert reserve_calls == []

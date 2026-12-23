"""Pairing, devices, station requests, and station pins (guard rows C12-C16, C21) are accessed only
when the database mode allows file stores and the store is not sealed."""
from __future__ import annotations

import contextlib
import os
import threading
from types import SimpleNamespace

import pytest

from spoolwarden import config
from spoolwarden import datastore_mode as dm
from spoolwarden import pairing, station_client, station_requests
from spoolwarden.profiles import statexml

pytestmark = pytest.mark.datastore_record   # these tests write their own record
posix_only = pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")  # mark

_FIELDS = {dm.HOME: {}, dm.LEGACY_SPLIT: {},                         # valid record fields per mode (tests below)
           dm.ENTERPRISE_PG: {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"},
           dm.RECOVERY_REQUIRED: {"reason": "cutover_row", "generation": 2},
           dm.MIGRATING: {"earlier_mode": dm.HOME, "generation": 2}}


@pytest.fixture
def rec(tmp_path, monkeypatch):
    """Point datastore_mode and config.paths() at tmp_path; returns a writer: rec(mode)."""
    d = tmp_path / "authority"
    d.mkdir()
    path = d / dm.RECORD_NAME
    etc_dir = tmp_path / "etc"
    state_dir = tmp_path / "state"
    paths = config.Paths(
        etc=etc_dir,
        state=state_dir,
        backups=tmp_path / "backups",
        opt=tmp_path / "opt",
        web=tmp_path / "web",
    )
    monkeypatch.setattr(dm, "record_path", lambda: path)
    monkeypatch.setattr(config, "paths", lambda: paths)
    monkeypatch.setattr(config, "load", lambda: {"port": 7125})
    dm.forget_cache()

    def write(mode: str):
        path.write_bytes(dm.render(dm.Record(mode=mode, **_FIELDS[mode])))
        dm.forget_cache()
    yield write
    dm.forget_cache()


def _ensure_cert(etc_dir):
    pairing.make_cert("hub.local", ["127.0.0.1"], etc_dir)


@posix_only
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_stores_open_in_home_and_legacy_split(rec, mode):
    rec(mode)
    _ensure_cert(config.paths().etc)
    hid = pairing.hub_id()
    assert hid and (config.paths().state / "pairing_hub_id.xml").is_file()

    p = pairing.issue("phone")
    tok = pairing.redeem_code(p.code)
    auth = pairing.authorize(tok)
    assert auth is not None
    dev_id = auth[0]
    pairing.remember_pc_sync_binding("sess1", dev_id)
    assert pairing.pc_sync_binding("sess1", dev_id) == (dev_id, None)
    assert pairing.set_role_by_name("phone", pairing.VIEWER_ROLE) == 1
    assert pairing.role_of(dev_id) == pairing.VIEWER_ROLE
    assert len(pairing.devices()) >= 1
    assert pairing.revoke(dev_id) is True

    secret = "a" * 64
    rid = "b" * 64
    commit = station_requests.commitment(secret)
    asked = station_requests.ask(rid, commit, "bench", "10.0.0.2")
    assert "nonce" in asked
    station_requests.reveal(rid, secret)
    pending = station_requests.pending()
    assert len(pending) == 1
    station_requests.decide(pending[0]["id"], True)
    status, body = station_requests.poll(rid)
    assert status == 200 and body["token"]
    station_id = pairing.authorize(body["token"])[0]
    assert pairing.record_station_hello(station_id, "c" * 64, 8443, "1.0") is True
    assert pairing.station_info() is not None
    assert station_client.proof_key() is not None
    assert pairing.record_station_hello(station_id, "", 80, "1.0", plain="why") is True
    assert pairing.station_plain_reason() == "why"

    fp = "d" * 64
    station_client.pin_set("tag", "http://station:8080", fp)
    assert station_client.pin_get("tag", "http://station:8080") == fp


@posix_only
@pytest.mark.parametrize("mode,reason", [
    (dm.RECOVERY_REQUIRED, "cutover_row"),
    (dm.ENTERPRISE_PG, "sealed_source"),
    (dm.MIGRATING, "migrating"),
])
def test_refused_modes_create_nothing_and_keep_reason(rec, mode, reason):
    rec(mode)
    if mode == dm.ENTERPRISE_PG:    # C13 is in PostgreSQL: issue() checks cert.pem before reaching moved_store.write()
        _ensure_cert(config.paths().etc)
    calls = [
        ("C12", pairing.hub_id),
        ("C13", pairing._load_devices),
        ("C13", pairing.devices),
        ("C13", lambda: pairing.role_of("d1")),
        ("C13", pairing.station_info),
        ("C13", pairing.station_plain_reason),
        ("C13", station_client.proof_key),
        ("C13", lambda: pairing.issue("phone")),
        ("C14", lambda: pairing.redeem_code("123456")),
        ("C13", lambda: pairing.authorize("tok")),
        ("C13", lambda: pairing.revoke("d1")),
        ("C13", lambda: pairing.set_role_by_name("phone", "viewer")),
        ("C13", lambda: pairing.record_station_hello("d1", "a" * 64, 8443, "1.0")),
        ("C13", lambda: pairing.record_station_hello("d1", "", 80, "1.0", plain="why")),
        ("C16", lambda: pairing.remember_pc_sync_binding("sess1", "d1")),
        ("C16", lambda: pairing.pc_sync_binding("sess1", "d1")),
        ("C15", lambda: station_requests.ask("b" * 64, "c" * 64, "bench", "10.0.0.2")),
        ("C15", lambda: station_requests.reveal("b" * 64, "a" * 64)),
        ("C15", lambda: station_requests.poll("b" * 64)),
        ("C15", station_requests.pending),
        ("C15", lambda: station_requests.decide("0123456789ab", True)),
        ("C21", lambda: station_client.pin_set("tag", "k", "a" * 64)),
        ("C21", lambda: station_client.pin_get("tag", "k")),
    ]
    from spoolwarden.enterprise.store.errors import Unreachable
    expected_action = dm.RECORD_ACTIONS["cutover_row"] if mode == dm.RECOVERY_REQUIRED else dm.ACTIONS[reason]
    allowed = (dm.DatastoreRefused, Unreachable) if mode == dm.ENTERPRISE_PG else dm.DatastoreRefused
    for code, call in calls:
        with pytest.raises(allowed) as e:
            call()
        if isinstance(e.value, dm.DatastoreRefused):
            assert e.value.reason == reason and e.value.action == expected_action and code in e.value.detail
        assert not (config.paths().state / "pairing.lock").exists()
    assert not config.paths().state.exists()


@posix_only
def test_sealed_stores_refused_in_home(rec):
    rec(dm.HOME)
    state = config.paths().state
    state.mkdir(parents=True, exist_ok=True)
    cases = [
        ("C12", "pairing_hub_id.xml", [pairing.hub_id]),
        ("C13", "devices.xml", [
            pairing._load_devices,
            pairing.devices,
            lambda: pairing.role_of("d1"),
            pairing.station_info,
            pairing.station_plain_reason,
            station_client.proof_key,
            lambda: pairing.issue("phone"),
            lambda: pairing.authorize("tok"),
            lambda: pairing.revoke("d1"),
            lambda: pairing.set_role_by_name("phone", "viewer"),
            lambda: pairing.record_station_hello("d1", "a" * 64, 8443, "1.0"),
            lambda: pairing.record_station_hello("d1", "", 80, "1.0", plain="why"),
        ]),
        ("C14", "pending.xml", [lambda: pairing.redeem_code("123456"), lambda: pairing.issue("phone")]),
        ("C14", "spent.xml", [lambda: pairing.redeem_code("123456"), lambda: pairing.issue("phone")]),
        ("C16", "pc-sync-bindings.xml", [
            lambda: pairing.remember_pc_sync_binding("sess1", "d1"),
            lambda: pairing.pc_sync_binding("sess1", "d1"),
        ]),
        ("C15", "station-requests.xml", [
            lambda: station_requests.ask("b" * 64, "c" * 64, "bench", "10.0.0.2"),
            lambda: station_requests.reveal("b" * 64, "a" * 64),
            lambda: station_requests.poll("b" * 64),
            station_requests.pending,
            lambda: station_requests.decide("0123456789ab", True),
        ]),
        ("C21", "pins.xml", [
            lambda: station_client.pin_set("tag", "k", "a" * 64),
            lambda: station_client.pin_get("tag", "k"),
        ]),
    ]
    for code, fname, calls in cases:
        seal = dm.seal_path(state / fname)
        seal.write_text("c1", encoding="utf-8")
        try:
            for call in calls:
                with pytest.raises(dm.DatastoreRefused) as e:
                    call()
                assert (
                    e.value.reason == "sealed_source"
                    and e.value.action == dm.ACTIONS["sealed_source"]
                    and code in e.value.detail
                )
                assert not (state / "pairing.lock").exists()
        finally:
            seal.unlink()


@posix_only
def test_seal_after_initial_home_populate_refuses_reads_and_writes(rec):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    p = pairing.issue("phone")
    tok = pairing.redeem_code(p.code)
    dev_id = pairing.authorize(tok)[0]
    station_client.pin_set("tag", "http://station:8080", "a" * 64)
    state = config.paths().state

    dev_seal = dm.seal_path(state / "devices.xml")
    (state / "pairing.lock").unlink(missing_ok=True)
    dev_seal.write_text("c1", encoding="utf-8")
    try:
        for call in (
            pairing.devices,
            pairing._load_devices,
            station_client.proof_key,
            lambda: pairing.issue("phone2"),
            lambda: pairing.revoke(dev_id),
        ):
            with pytest.raises(dm.DatastoreRefused) as e:
                call()
            assert (
                e.value.reason == "sealed_source"
                and e.value.action == dm.ACTIONS["sealed_source"]
                and "C13" in e.value.detail
            )
            assert not (state / "pairing.lock").exists()
    finally:
        dev_seal.unlink()

    pin_seal = dm.seal_path(state / "pins.xml")
    (state / "pairing.lock").unlink(missing_ok=True)
    pin_seal.write_text("c1", encoding="utf-8")
    try:
        for call in (
            lambda: station_client.pin_get("tag", "http://station:8080"),
            lambda: station_client.pin_set("tag", "http://station:8080", "b" * 64),
        ):
            with pytest.raises(dm.DatastoreRefused) as e:
                call()
            assert (
                e.value.reason == "sealed_source"
                and e.value.action == dm.ACTIONS["sealed_source"]
                and "C21" in e.value.detail
            )
            assert not (state / "pairing.lock").exists()
    finally:
        pin_seal.unlink()


@posix_only
def test_seal_between_two_opens_of_multi_open_operation(rec, monkeypatch):
    rec(dm.HOME)
    station_client.pin_set("tag", "http://station:8080", "a" * 64)
    state = config.paths().state
    seal = dm.seal_path(state / "pins.xml")
    orig_read = station_client._read_pins

    def read_then_seal():
        pins = orig_read()
        seal.write_text("c1", encoding="utf-8")
        return pins

    monkeypatch.setattr(station_client, "_read_pins", read_then_seal)
    try:
        with pytest.raises(dm.DatastoreRefused) as e:
            station_client.pin_set("tag", "http://station:8080", "b" * 64)
        assert (
            e.value.reason == "sealed_source"
            and e.value.action == dm.ACTIONS["sealed_source"]
            and "C21" in e.value.detail
        )
    finally:
        if seal.exists():
            seal.unlink()
    monkeypatch.setattr(station_client, "_read_pins", orig_read)
    assert station_client.pin_get("tag", "http://station:8080") == "a" * 64


@posix_only
def test_authorize_unclaimed_token_with_sealed_pending_or_spent(rec):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    p = pairing.issue("phone")
    tok = p.token
    state = config.paths().state
    (state / "pairing.lock").unlink(missing_ok=True)
    pending_before = (state / "pending.xml").read_bytes()

    for fname in ("pending.xml", "spent.xml"):
        seal = dm.seal_path(state / fname)
        seal.write_text("c1", encoding="utf-8")
        try:
            with pytest.raises(dm.DatastoreRefused) as e:
                pairing.authorize(tok)
            assert (
                e.value.reason == "sealed_source"
                and e.value.action == dm.ACTIONS["sealed_source"]
                and "C14" in e.value.detail
            )
            assert (state / "pending.xml").read_bytes() == pending_before
        finally:
            seal.unlink()


def test_guard_list_rejects_unknown_store():
    with pytest.raises(ValueError, match="unknown pairing store"):
        pairing._guard_list("unknown.json")


@posix_only
def test_redeem_code_with_devices_sealed_during_lock_wait(rec, monkeypatch):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    p = pairing.issue("phone")
    state = config.paths().state
    pending_before = (state / "pending.xml").read_bytes()
    spent_existed = (state / "spent.xml").exists()
    spent_before = (state / "spent.xml").read_bytes() if spent_existed else None
    seal = dm.seal_path(state / "devices.xml")
    orig_locked = pairing._locked
    sealed_once = False

    @contextlib.contextmanager
    def lock_then_seal():
        nonlocal sealed_once
        with orig_locked():
            if not sealed_once:
                sealed_once = True
                seal.write_text("c1", encoding="utf-8")
            yield

    monkeypatch.setattr(pairing, "_locked", lock_then_seal)
    try:
        with pytest.raises(dm.DatastoreRefused) as e:
            pairing.redeem_code(p.code)
        assert (
            e.value.reason == "sealed_source"
            and e.value.action == dm.ACTIONS["sealed_source"]
            and "C13" in e.value.detail
        )
        assert (state / "pending.xml").read_bytes() == pending_before
        if spent_existed:
            assert (state / "spent.xml").read_bytes() == spent_before
        else:
            assert not (state / "spent.xml").exists()
    finally:
        seal.unlink(missing_ok=True)
    monkeypatch.setattr(pairing, "_locked", orig_locked)
    tok = pairing.redeem_code(p.code)
    assert pairing.authorize(tok) is not None


@posix_only
@pytest.mark.parametrize("device_id", [None, "350135189090"], ids=["random-id", "number-like-id"])
def test_redeem_code_rolls_back_when_event_sink_refuses(rec, monkeypatch, device_id):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    with monkeypatch.context() as mp:
        if device_id:  # an id that reads as a number is stored as an element, not an attribute (F66)
            fixed = SimpleNamespace(hex=device_id + "0" * 20)
            mp.setattr(pairing, "uuid", SimpleNamespace(uuid4=lambda: fixed))
        p = pairing.issue("phone")
    state = config.paths().state
    pending_before = (state / "pending.xml").read_bytes()
    devices_tag = statexml.tag_of(state / "devices.json")
    devices_before = statexml.loads_list((state / "devices.xml").read_bytes(), devices_tag)
    assert device_id is None or devices_before[0]["id"] == device_id
    spent_existed = (state / "spent.xml").exists()
    spent_before = (state / "spent.xml").read_bytes() if spent_existed else None

    def refuse_emit(*_args, **_kwargs):
        raise dm.DatastoreRefused("sealed_source", "events.sqlite3: G1 sealed", action=dm.ACTIONS["sealed_source"])

    with monkeypatch.context() as mp:
        mp.setattr(pairing.event_sink, "emit", refuse_emit)
        with pytest.raises(dm.DatastoreRefused) as e:
            pairing.redeem_code(p.code)
        assert e.value.reason == "sealed_source" and e.value.action == dm.ACTIONS["sealed_source"]
    assert pairing._read("pending.json") and any(row["code"] == p.code for row in pairing._read("pending.json"))
    assert len(pairing._read("devices.json")) == 1
    assert pairing._read("devices.json")[0]["claimed"] is None
    if spent_existed:
        assert len(pairing._read("spent.json")) == len(
            [row for row in pairing._read("spent.json") if row]
        )
        assert (state / "spent.xml").read_bytes() == spent_before
    else:
        assert pairing._read("spent.json") == []
    assert (state / "pending.xml").read_bytes() == pending_before
    # Parsed, not bytes: taking the redeem back may write the same values in another element order.
    assert statexml.loads_list((state / "devices.xml").read_bytes(), devices_tag) == devices_before

    tok = pairing.redeem_code(p.code)
    assert pairing.authorize(tok) is not None


@posix_only
def test_station_decide_rolls_back_when_c15_sealed_before_publish(rec, monkeypatch):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    secret = "a" * 64
    rid = "b" * 64
    station_requests.ask(rid, station_requests.commitment(secret), "bench", "10.0.0.2")
    station_requests.reveal(rid, secret)
    req_id = station_requests.pending()[0]["id"]
    state = config.paths().state
    seal = dm.seal_path(state / "station-requests.xml")
    orig_redeem = pairing.redeem_code

    def redeem_then_seal(code):
        tok = orig_redeem(code)
        seal.write_text("c1", encoding="utf-8")
        return tok

    monkeypatch.setattr(pairing, "redeem_code", redeem_then_seal)
    try:
        with pytest.raises(dm.DatastoreRefused) as e:
            station_requests.decide(req_id, True)
        assert (
            e.value.reason == "sealed_source"
            and e.value.action == dm.ACTIONS["sealed_source"]
            and "C15" in e.value.detail
        )
        assert pairing.devices() == []
    finally:
        seal.unlink(missing_ok=True)
        station_requests._UNFETCHED.clear()
    monkeypatch.setattr(pairing, "redeem_code", orig_redeem)
    res = station_requests.decide(req_id, True)
    assert res == {"name": "bench", "approved": True}
    assert len(pairing.devices()) == 1
    status, body = station_requests.poll(rid)
    assert status == 200 and body["token"]
    assert pairing.authorize(body["token"]) is not None


@posix_only
def test_expired_unfetched_approval_preserved_and_recovered_when_c13_unsealed(rec, monkeypatch):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    station_requests._UNFETCHED.clear()
    now_box = [1000.0]
    monkeypatch.setattr(station_requests.time, "time", lambda: now_box[0])
    secret = "a" * 64
    rid = "b" * 64
    station_requests.ask(rid, station_requests.commitment(secret), "bench", "10.0.0.2")
    station_requests.reveal(rid, secret)
    req_id = station_requests.pending()[0]["id"]
    station_requests.decide(req_id, True)
    assert len(pairing.devices()) == 1

    now_box[0] = 1000.0 + station_requests.TTL + 10.0
    state = config.paths().state
    dev_seal = dm.seal_path(state / "devices.xml")
    dev_seal.write_text("c1", encoding="utf-8")
    try:
        with pytest.raises(dm.DatastoreRefused) as e:
            station_requests.pending()
        assert (
            e.value.reason == "sealed_source"
            and e.value.action == dm.ACTIONS["sealed_source"]
            and "C13" in e.value.detail
        )
        rows = pairing._read("station-requests.json")
        assert len(rows) == 1 and rows[0]["state"] == "revoke_pending" and rows[0].get("token")
    finally:
        dev_seal.unlink(missing_ok=True)

    assert station_requests.pending() == []
    assert pairing.devices() == []
    assert pairing._read("station-requests.json") == []
    assert not station_requests._UNFETCHED


@posix_only
def test_redeem_code_rollback_preserves_concurrent_mutation(rec, monkeypatch):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    p1 = pairing.issue("phone1")
    p2 = pairing.issue("phone2")
    tok2_box = []
    orig_emit = pairing.event_sink.emit

    def emit_with_concurrent_pairing(kind, entity, meta):
        if entity.get("id") == p1.device_id:
            tok2_box.append(pairing.redeem_code(p2.code))
            raise dm.DatastoreRefused(
                "sealed_source",
                "events.sqlite3: G1 sealed",
                action=dm.ACTIONS["sealed_source"],
            )
        return orig_emit(kind, entity, meta)

    with monkeypatch.context() as mp:
        mp.setattr(pairing.event_sink, "emit", emit_with_concurrent_pairing)
        with pytest.raises(dm.DatastoreRefused):
            pairing.redeem_code(p1.code)

    pending_codes = {row["code"] for row in pairing._read("pending.json")}
    assert p1.code in pending_codes
    assert p2.code not in pending_codes
    devs_by_id = {d["id"]: d for d in pairing._read("devices.json")}
    assert devs_by_id[p1.device_id]["claimed"] is None
    assert devs_by_id[p2.device_id]["claimed"] is not None
    assert pairing.authorize(tok2_box[0])[0] == p2.device_id
    tok1 = pairing.redeem_code(p1.code)
    assert pairing.authorize(tok1)[0] == p1.device_id


@posix_only
def test_failed_pair_event_does_not_revive_a_revoked_devices_code(rec, monkeypatch):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    issued = pairing.issue("phone")

    def revoke_before_refusal(kind, entity, meta):
        if kind == "device.paired":
            assert pairing.revoke(issued.device_id)
            raise dm.DatastoreRefused("sealed_source", "events.sqlite3 sealed", action=dm.ACTIONS["sealed_source"])

    with monkeypatch.context() as mp:
        mp.setattr(pairing.event_sink, "emit", revoke_before_refusal)
        with pytest.raises(dm.DatastoreRefused):
            pairing.redeem_code(issued.code)

    assert not pairing.devices()
    assert all(row["code"] != issued.code for row in pairing._read("pending.json"))
    assert any(row["hash"] == pairing._hash(issued.code) for row in pairing._read("spent.json"))
    with pytest.raises(pairing.CodeSpent):
        pairing.redeem_code(issued.code)


@posix_only
@pytest.mark.parametrize("approve", [True, False])
def test_displaced_before_station_redemption_retires_the_code(rec, monkeypatch, approve):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    monkeypatch.setattr(station_requests, "_UNFETCHED", [])
    secret, rid = "a" * 64, "b" * 64
    station_requests.ask(rid, station_requests.commitment(secret), "bench", "10.0.0.2")
    station_requests.reveal(rid, secret)
    req_id = station_requests.pending()[0]["id"]
    redeem = pairing.redeem_code
    phone = pairing.issue("phone")
    for _ in range(pairing.MAX_ATTEMPTS - 1):
        with pytest.raises(pairing.PairingError):
            redeem("wrong")
    remaining = pairing._read("pending.json")
    assert len(remaining) == 1 and remaining[0]["attempts"] == pairing.MAX_ATTEMPTS - 1
    displaced = []

    def decide_before_redeem(issued):
        displaced.append(next(p["code"] for p in pairing._read("pending.json") if p["device"] != phone.device_id))
        monkeypatch.setattr(pairing, "redeem_code", redeem)
        assert station_requests.decide(req_id, approve)["approved"] is approve
        assert pairing._read("pending.json") == remaining
        return redeem(issued)

    monkeypatch.setattr(pairing, "redeem_code", decide_before_redeem)
    with pytest.raises(station_requests.RequestError) as error:
        station_requests.decide(req_id, True)
    assert error.value.status == 404
    assert pairing._read("pending.json") == remaining
    assert pairing.authorize(redeem(phone.code))[0] == phone.device_id
    pairing.revoke(phone.device_id)
    assert pairing._read("pending.json") == []
    with pytest.raises(pairing.CodeSpent):
        redeem(displaced[0])
    assert not station_requests._UNFETCHED
    status, body = station_requests.poll(rid)
    if approve:
        assert status == 200 and pairing.authorize(body["token"]) is not None
        assert len(pairing.devices()) == 1
    else:
        assert status == 410 and not pairing.devices()


@posix_only
def test_station_code_locked_out_before_redemption_releases_claim_for_retry(rec, monkeypatch):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    monkeypatch.setattr(station_requests, "_UNFETCHED", [])
    secret, rid = "a" * 64, "b" * 64
    station_requests.ask(rid, station_requests.commitment(secret), "bench", "10.0.0.2")
    station_requests.reveal(rid, secret)
    req_id = station_requests.pending()[0]["id"]
    redeem = pairing.redeem_code

    def lock_out_before_redeem(issued):
        for _ in range(pairing.MAX_ATTEMPTS):
            with pytest.raises(pairing.PairingError):
                redeem("wrong")
        assert pairing._read("pending.json") == []
        return redeem(issued)

    with monkeypatch.context() as mp:
        mp.setattr(pairing, "redeem_code", lock_out_before_redeem)
        with pytest.raises(station_requests.RequestError) as error:
            station_requests.decide(req_id, True)
    assert error.value.status == 409
    row, = pairing._read("station-requests.json")
    assert row["id"] == req_id and row["state"] == "pending"
    assert not {"claiming_device", "claiming_at", "claim_owner"}.intersection(row)
    assert not pairing.devices()
    assert station_requests.decide(req_id, True)["approved"]
    status, body = station_requests.poll(rid)
    assert status == 200 and pairing.authorize(body["token"]) is not None
    assert len(pairing.devices()) == 1


@posix_only
@pytest.mark.parametrize("approve", [True, False])
def test_displaced_station_claim_survives_refused_cleanup_and_restart(rec, monkeypatch, approve):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    monkeypatch.setattr(station_requests, "_UNFETCHED", [])
    secret, rid = "a" * 64, "b" * 64
    station_requests.ask(rid, station_requests.commitment(secret), "bench", "10.0.0.2")
    station_requests.reveal(rid, secret)
    req_id = station_requests.pending()[0]["id"]
    seal = dm.seal_path(config.paths().state / "devices.xml")
    redeem, drain = pairing.redeem_code, station_requests._drop_unfetched
    displaced = []

    def seal_then_drain():
        # The other tab has written its decision, but cleanup can no longer touch C13.
        seal.write_text("c1", encoding="utf-8")
        drain()

    def redeem_then_decide(code):
        token = redeem(code)
        displaced.append(token)
        with monkeypatch.context() as mp:
            mp.setattr(pairing, "redeem_code", redeem)
            mp.setattr(station_requests, "_drop_unfetched", seal_then_drain)
            try:
                station_requests.decide(req_id, approve)
            except dm.DatastoreRefused as exc:
                assert "C13" in exc.detail
        return token

    monkeypatch.setattr(pairing, "redeem_code", redeem_then_decide)
    try:
        with pytest.raises(station_requests.RequestError) as error:
            station_requests.decide(req_id, True)
        assert error.value.status == 404
        assert seal.exists()
        station_requests._UNFETCHED.clear()
        monkeypatch.setattr(station_requests, "_CLAIM_OWNER", "restarted")
    finally:
        seal.unlink(missing_ok=True)

    assert pairing.authorize(displaced[0]) is not None
    assert station_requests.pending() == []
    assert pairing.authorize(displaced[0]) is None
    status, body = station_requests.poll(rid)
    if approve:
        assert status == 200 and pairing.authorize(body["token"]) is not None
        assert len(pairing.devices()) == 1
    else:
        assert status == 410 and not pairing.devices()
    assert not station_requests._UNFETCHED


@posix_only
def test_drop_unfetched_concurrent_two_callers(rec, monkeypatch):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    station_requests._UNFETCHED.clear()
    now_box = [1000.0]
    monkeypatch.setattr(station_requests.time, "time", lambda: now_box[0])

    for i in range(2):
        secret = f"{i}" * 64
        rid = f"{i + 2}" * 64
        station_requests.ask(rid, station_requests.commitment(secret), f"bench{i}", f"10.0.0.{i + 2}")
        station_requests.reveal(rid, secret)
    for req in station_requests.pending():
        station_requests.decide(req["id"], True)
    assert len(pairing.devices()) == 2

    now_box[0] = 1000.0 + station_requests.TTL + 10.0
    barrier = threading.Barrier(2)
    errors = []

    def worker():
        try:
            barrier.wait(timeout=5)
            station_requests.pending()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert pairing.devices() == []
    assert pairing._read("station-requests.json") == []
    assert not station_requests._UNFETCHED


@posix_only
def test_station_decide_cleans_up_unpublished_device_across_restart_when_c15_and_c13_refuse(rec, monkeypatch):
    rec(dm.HOME)
    _ensure_cert(config.paths().etc)
    station_requests._UNFETCHED.clear()
    now_box = [1000.0]
    monkeypatch.setattr(station_requests.time, "time", lambda: now_box[0])
    secret = "a" * 64
    rid = "b" * 64
    station_requests.ask(rid, station_requests.commitment(secret), "bench", "10.0.0.2")
    station_requests.reveal(rid, secret)
    req_id = station_requests.pending()[0]["id"]

    state = config.paths().state
    c15_seal = dm.seal_path(state / "station-requests.xml")
    c13_seal = dm.seal_path(state / "devices.xml")
    orig_redeem = pairing.redeem_code

    def redeem_then_seal_both(code):
        tok = orig_redeem(code)
        c15_seal.write_text("c1", encoding="utf-8")
        c13_seal.write_text("c1", encoding="utf-8")
        return tok

    monkeypatch.setattr(pairing, "redeem_code", redeem_then_seal_both)
    try:
        with pytest.raises(dm.DatastoreRefused) as e:
            station_requests.decide(req_id, True)
        assert "C15" in e.value.detail
        # Simulate process restart: in-memory queue is lost while both stores were sealed.
        station_requests._UNFETCHED.clear()
        now_box[0] += station_requests.CLAIM_GRACE + 1.0
    finally:
        c15_seal.unlink(missing_ok=True)
        c13_seal.unlink(missing_ok=True)

    assert station_requests.pending() == []
    assert pairing.devices() == []
    assert pairing._read("station-requests.json") == []
    assert not station_requests._UNFETCHED

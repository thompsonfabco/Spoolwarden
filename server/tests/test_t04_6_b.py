"""Devices (T04-6 group B) in ENTERPRISE_PG: pairing hub id (C12), paired devices (C13), pending and spent codes (C14),
station requests (C15, secrets sealed), PC sync bindings (C16) and certificate pins (C21) live in the devices schema
(migration 0057). HOME and LEGACY_SPLIT keep today's files and never open the database."""
from __future__ import annotations

import hashlib

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import config, datastore_mode as dm, moved_store, pairing, station_client, station_requests as sr


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for k in ("ETC", "STATE", "BACKUPS", "OPT"):
        monkeypatch.setenv(f"FK_{k}", str(tmp_path / k.lower()))
    (tmp_path / "state").mkdir()
    pairing.make_cert("fkhost", ["192.168.1.5"], config.paths().etc)
    return tmp_path


def _rows(table: str, order: str) -> list[dict]:
    with moved_store.read() as tx:
        tx.cur.execute(f"SELECT * FROM {table} ORDER BY {order}")
        names = [d[0] for d in tx.cur.description]
        return [dict(zip(names, r)) for r in tx.cur.fetchall()]


def _state_files(env) -> list[str]:
    return sorted(p.name for p in (env / "state").iterdir() if not p.name.endswith(".lock"))


# ---- HOME and LEGACY_SPLIT: today's files, never the database

@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_file_modes_keep_the_files(env, monkeypatch, mode):
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(mode))

    def _no_db(*_a, **_k):
        raise AssertionError("a file mode opened the database")

    monkeypatch.setattr(moved_store, "write", _no_db)
    monkeypatch.setattr(moved_store, "read", _no_db)
    hid = pairing.hub_id()
    assert hid == pairing.hub_id()
    p = pairing.issue("phone")
    assert pairing._read("pending.json")[0]["code"] == p.code      # the file keeps the code, as before
    token = pairing.redeem_code(p.code)
    assert pairing.check(token) == p.device_id
    station_client.pin_set("tag", "https://h:5002", "AB" * 32)
    assert station_client.pin_get("tag", "https://h:5002") == "ab" * 32
    names = _state_files(env)
    for name in ("devices.xml", "pending.xml", "spent.xml", "pairing_hub_id.xml", "pins.xml"):
        assert name in names


# ---- ENTERPRISE_PG

def test_pairing_lives_in_the_database_and_keeps_no_code(env, moved_pg):  # noqa: F811
    p = pairing.issue("phone")
    invites = _rows("devices.pairing_invite", "code_hmac")
    assert len(invites) == 1 and invites[0]["device_id"] == p.device_id
    assert invites[0]["code_hmac"] != hashlib.sha256(p.code.encode()).hexdigest()   # keyed, not the plain digest
    token = pairing.redeem_code(p.code)
    assert pairing.authorize(token)[0] == p.device_id
    assert [d["id"] for d in pairing.devices()] == [p.device_id]
    assert _rows("devices.pairing_invite", "code_hmac") == []
    assert len(_rows("devices.pairing_spent_code", "spent_at")) == 1
    with pytest.raises(pairing.CodeSpent):
        pairing.redeem_code(p.code)                     # the spent digest tells "used" from "never issued"
    device = _rows("devices.paired_device", "device_id")[0]
    assert device["token_hash"] == hashlib.sha256(token.encode()).hexdigest() and device["claimed_at"] is not None
    assert not {"devices.xml", "pending.xml", "spent.xml", "devices.json"} & set(_state_files(env))  # no list file


def test_a_wrong_code_counts_even_though_it_raises(moved_pg):  # noqa: F811
    p = pairing.issue("phone")
    wrong = "000000" if p.code != "000000" else "111111"
    with pytest.raises(pairing.PairingError):
        pairing.redeem_code(wrong)
    assert _rows("devices.pairing_invite", "code_hmac")[0]["attempts"] == 1     # committed, not rolled back
    for _ in range(4):
        with pytest.raises(pairing.PairingError):
            pairing.redeem_code(wrong)
    assert _rows("devices.pairing_invite", "code_hmac") == []
    with pytest.raises(pairing.CodeSpent):
        pairing.redeem_code(p.code)


def test_qr_claim_revoke_and_station_hello(moved_pg):  # noqa: F811
    p = pairing.issue("station", scope="station")
    assert pairing.authorize(p.token) == (p.device_id, "station")           # first use claims it
    assert _rows("devices.pairing_invite", "code_hmac") == []
    assert pairing.record_station_hello(p.device_id, "ab" * 32, 8443, "1.2.3")
    info = pairing.station_info()
    assert (info["fp"], info["port"], info["version"]) == ("ab" * 32, 8443, "1.2.3")
    assert _rows("devices.paired_device", "device_id")[0]["body"]["fp"] == "ab" * 32
    assert pairing.revoke(p.device_id)
    assert pairing.authorize(p.token) is None and pairing.devices() == []


def test_hub_id_is_made_once(moved_pg):  # noqa: F811
    hid = pairing.hub_id()
    assert hid == pairing.hub_id() and len(hid) == 32
    assert [r["hub_id"] for r in _rows("devices.hub", "singleton")] == [hid]


def test_pc_sync_binding(moved_pg):  # noqa: F811
    p = pairing.issue("pc", scope=pairing.PC_SYNC_SCOPE)
    pairing.authorize(p.token)
    pairing.remember_pc_sync_binding("session-1", p.device_id)
    assert pairing.pc_sync_binding("session-1", None) == (p.device_id, pairing.PC_SYNC_SCOPE)
    row = _rows("devices.pc_sync_binding", "session_hash")[0]
    assert row["session_hash"] == hashlib.sha256(b"session-1").hexdigest() and row["device_id"] == p.device_id


def test_station_request_secrets_are_sealed(moved_pg):  # noqa: F811
    rid, secret = "a" * 64, "b" * 64
    sr._ask(rid, sr.commitment(secret), "bench", "10.0.0.9")
    sr._reveal(rid, secret)
    rows = _rows("devices.station_request", "row_id")
    assert len(rows) == 1 and rows[0]["state"] == "pending" and "secret" not in rows[0]["body"]
    sealed = _rows("ops.sealed_secret", "key")
    assert [(r["store"], r["key"]) for r in sealed] == [("C15", f"{rows[0]['row_id']}:secret")]
    assert secret not in sealed[0]["value_enc"]
    shown = sr._pending()
    assert len(shown) == 1 and shown[0]["name"] == "bench"
    assert shown[0]["code"] == sr.comparison_code(sr._fingerprint(), secret, rows[0]["body"]["nonce"])
    assert sr.poll(rid)[0] == 202


def test_station_request_approval_hands_out_the_token(moved_pg):  # noqa: F811
    rid, secret = "c" * 64, "d" * 64
    sr.ask(rid, sr.commitment(secret), "bench", "10.0.0.9")
    sr.reveal(rid, secret)
    sr.decide(sr._pending()[0]["id"], True)
    status, body = sr.poll(rid)
    assert status == 200 and pairing.authorize(body["token"])[1] == "station"
    assert [r["key"].split(":")[1] for r in _rows("ops.sealed_secret", "key")] == ["secret", "token"]


def test_pins(moved_pg):  # noqa: F811
    assert station_client.pin_get("tag", "https://h:5002") is None
    station_client.pin_set("tag", "https://h:5002", "AB" * 32)
    station_client.pin_set("reader", "https://g:7915", "cd" * 32)
    assert station_client.pin_get("tag", "https://h:5002") == "ab" * 32
    assert station_client.pin_get("reader", "https://h:5002") is None
    station_client.pin_set("tag", "https://h:5002", None)
    assert station_client.pin_get("tag", "https://h:5002") is None
    assert [(r["kind"], r["key"]) for r in _rows("devices.endpoint_pin", "kind")] == [("reader", "https://g:7915")]


def test_unreachable_database_refuses(moved_unreachable):  # noqa: F811
    with pytest.raises(moved_store.Unreachable):
        pairing.authorize("x" * 43)
    with pytest.raises(moved_store.Unreachable):
        pairing.hub_id()
    with pytest.raises(moved_store.Unreachable):
        station_client.pin_get("tag", "https://h:5002")     # never "no pin", which would re-pin
    with pytest.raises(moved_store.Unreachable):
        station_client._station_info()                      # never plain HTTP
    with pytest.raises(moved_store.Unreachable):
        station_client.proof_key()

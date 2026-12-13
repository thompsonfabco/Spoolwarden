"""RTA-X0176, owner decision 3A, against PostgreSQL: an unknown, a revoked and an expired `fka_` token and a token
presented from outside its account's address list all get the same v0.8.2 answer (status, body byte for byte,
headers but the date). The store refuses all four in one function, so their internal reason is the same `rejected`
(the lane report says what a function that tells them apart would need); only a caller whose address the Hub cannot
read is told apart internally, as `rejected_no_address`."""
from __future__ import annotations

import logging

import enterprise_seal
import pytest
from starlette.testclient import TestClient

from spoolwarden import audit_read, config, event_sink, pairing, helper as setup_helper
from spoolwarden.api import create_app, middleware
from spoolwarden.enterprise import service_accounts
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.inventory_client import InventoryClient

V082_BODY = b'{"error":"unauthorized","message":"invalid or revoked service account token"}'  # v0.8.2's exact body


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    yield tmp_path
    helper_client.set_transport(None)


def _refusals() -> list[dict]:
    st = event_sink.StoreSink().store                                # the Enterprise database's event store
    found = st.read(0, limit=1000, audit=audit_read.token("cli"))["events"]   # security events need an audit reader
    return [e["data"] for e in found if e["kind"] == "auth.login_failed"
            and e["data"].get("method") == "service_account"]


def test_four_refusal_causes_look_the_same_to_the_caller(pg_role_conn, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    middleware._refusal_seen.clear()
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())  # as the Hub's main() sets it
    revoked, sa_r = service_accounts.create_service_account("gone-bot", "viewer", expires_in_days=30, created_by="cli")
    expired, sa_e = service_accounts.create_service_account("old-bot", "viewer", expires_in_days=30, created_by="cli")
    fenced, _ = service_accounts.create_service_account("lan-bot", "viewer", expires_in_days=30, created_by="cli",
                                                        allowed_cidrs=["10.20.0.0/16"])   # the test client is outside
    assert service_accounts.revoke_service_account(sa_r["id"]) is True
    with pg_role_conn("sw_owner") as conn:
        conn.execute("UPDATE identity.service_account SET expires_at = now() - interval '1 hour' WHERE id = %s",
                     (sa_e["id"],))
        conn.commit()
    app = create_app(sm=InventoryClient("http://127.0.0.1:9"))   # never reached: the middleware answers
    outside = TestClient(app, client=("192.0.2.50", 50000))       # a readable caller address outside 10.20.0.0/16
    unreadable = TestClient(app)                                  # the test client's own name is no address
    answers = []
    for c, tok in ((outside, "fka_" + "u" * 43), (outside, revoked), (outside, expired), (outside, fenced),
                   (unreadable, fenced)):
        r = c.get("/api/spools", headers={"Authorization": f"Bearer {tok}"})
        answers.append((r.status_code, r.content, {k: v for k, v in r.headers.items() if k.lower() != "date"}))
    assert answers[0][0] == 401 and answers[0][1] == V082_BODY
    assert all(a == answers[0] for a in answers), answers
    # throttled: the four refusals from 192.0.2.50 write one event, the unreadable address its own
    assert [(e["ip"], e["reason"]) for e in _refusals()] == [("192.0.2.50", "rejected"), ("", "rejected_no_address")]
    assert caplog.text.count("(reason: rejected)") == 1 and caplog.text.count("(reason: rejected_no_address)") == 1
    second = TestClient(app, client=("192.0.2.51", 50000))
    for _ in range(5):
        assert second.get("/api/spools", headers={"Authorization": f"Bearer {revoked}"}).content == V082_BODY
    assert [e["ip"] for e in _refusals()] == ["192.0.2.50", "", "192.0.2.51"]
    monkeypatch.setattr(middleware, "REFUSAL_EVENT_GAP", 0.0)        # the period is over
    assert outside.get("/api/spools", headers={"Authorization": f"Bearer {expired}"}).content == V082_BODY
    got = _refusals()
    assert [e["ip"] for e in got] == ["192.0.2.50", "", "192.0.2.51", "192.0.2.50"]
    assert int(got[3]["suppressed"]) == 3                            # the three held back from 192.0.2.50
    middleware._refusal_seen.clear()

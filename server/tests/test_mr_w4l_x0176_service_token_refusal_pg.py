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

from spoolwarden import config, pairing, helper as setup_helper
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


def test_four_refusal_causes_look_the_same_to_the_caller(pg_role_conn, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    events: list = []
    monkeypatch.setattr(middleware.event_sink, "emit", lambda kind, *a, **kw: events.append((kind, a[1]["reason"])))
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
    assert events == [("auth.login_failed", "rejected")] * 4 + [("auth.login_failed", "rejected_no_address")]
    assert caplog.text.count("(reason: rejected)") == 4 and caplog.text.count("(reason: rejected_no_address)") == 1

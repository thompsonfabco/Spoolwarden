"""`spoolwarden print-management gateway-client revoke` (review finding 3 of w4l-srv-b, found on main): the revoke called
`service_accounts.disable_service_account`, which does not exist, so every revoke raised AttributeError before the
binding was touched. It now deactivates the service account through `service_accounts.revoke_service_account` and
then disables the binding, in one helper transaction. The first test runs the command with the store faked; the
second runs the revoke against PostgreSQL."""
from __future__ import annotations

import contextlib
import hashlib
import json
from datetime import datetime, timedelta, timezone

from spoolwarden.enterprise.store.repos import production_gateway_clients, service_accounts as sa_repo
from spoolwarden.plugins.print_management.companion import identity

SA = "sa_w4lrevoke000001"  # the service account the tests revoke


class _Store:
    """store.get("helper") as the revoke uses it: one write transaction."""

    def __init__(self):
        self.tx = object()
        self.write = self

    @contextlib.contextmanager
    def helper(self):
        yield self.tx


def test_the_revoke_command_deactivates_the_account_then_the_binding(monkeypatch, capsys):
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    fake, calls = _Store(), []
    monkeypatch.setattr(identity.store, "get", lambda name="service": fake)
    monkeypatch.setattr(identity.service_accounts, "_require_root", lambda what: None)
    monkeypatch.setattr(sa_repo, "revoke_account", lambda tx, sid: calls.append(("account", tx, sid)) or True)
    monkeypatch.setattr(production_gateway_clients, "revoke_binding",
                        lambda tx, sid: calls.append(("binding", tx, sid)) or {"outcome": "ok", "service_account_id": sid})
    assert identity.gateway_client_command(["revoke", SA]) == 0
    assert calls == [("account", fake.tx, SA), ("binding", fake.tx, SA)]
    assert json.loads(capsys.readouterr().out)["outcome"] == "ok"


def test_revoke_against_postgresql(pg_role_conn, pg_store):
    from test_print_management_ownership import _login

    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        owner_id, _ = _login(cur, "w4l-revoke-owner", "administrator")
        cur.execute(
            "INSERT INTO identity.service_account(id, owner_id, name, role_id, token_hash, active, expires_at, created_by) "
            "VALUES(%s, %s, %s, 'administrator', %s, true, %s, %s)",
            (SA, owner_id, SA, hashlib.sha256(b"r" * 32).digest(), datetime.now(timezone.utc) + timedelta(days=7),
             owner_id),
        )
    with pg_store["helper"].write.helper() as wtx:
        up = production_gateway_clients.upsert_binding(wtx, service_account_id=SA, owner_id=owner_id,
                                                       client_kind="companion_submit", allowed_operations=("status",))
        assert up["outcome"] == "ok"
    with pg_store["helper"].write.helper() as wtx:
        res = identity.revoke_gateway_client(SA, tx=wtx)
    assert res["outcome"] == "ok"
    with owner.cursor() as cur:
        cur.execute("SELECT active FROM identity.service_account WHERE id = %s", (SA,))
        assert cur.fetchone()[0] is False
        cur.execute("SELECT enabled, revoked_at IS NOT NULL FROM production.gateway_client_binding "
                    "WHERE service_account_id = %s", (SA,))
        assert cur.fetchone() == (False, True)

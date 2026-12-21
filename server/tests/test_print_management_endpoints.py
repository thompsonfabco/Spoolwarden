"""AT-031 exercises the mounted endpoint registry and database restrictions using existing roles."""
import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import config
from spoolwarden.api import create_app
from spoolwarden.enterprise import policy
from test_enterprise_pg_ctx_catalog_grants import _seed_role
from test_print_management_ownership import _login


def test_private_endpoints_and_reviewed_binding(pg_role_conn, pg_store, tmp_path, monkeypatch):
    import psycopg
    from enterprise_seal import mint_test_session

    with pg_store["helper"].write.helper() as tx:
        current = policy.load_policy(tx=tx, apply_break_glass=False)
        current["step_up"]["production.gateway.manage"] = {"aal": 3, "max_age_s": 1, "min_level": 1}
        current["step_up"]["production.gateway.manage:RW"] = {"aal": 1, "max_age_s": 900, "min_level": 2}
        policy.save_policy(current, tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_role(cur, "legacy-fleet", {"printers.manage": 2})
        _seed_role(cur, "gateway-no-printer", {"production.gateway__status": 1, "production.fleet__view": 1})
        no_printer_id, no_printer = _login(cur, "ep-no-printer", "gateway-no-printer")
        admin_id, _ = _login(cur, "ep-admin", "administrator")
        other_id, other = _login(cur, "ep-other", "administrator")
        _, legacy = _login(cur, "ep-legacy", "legacy-fleet")
    admin, _ = mint_test_session(admin_id, auth_method="local", kind="client",
                                  auth_time=datetime.now(timezone.utc)-timedelta(seconds=30))
    stale, _ = mint_test_session(admin_id, auth_method="local", kind="client",
                                 auth_time=datetime.now(timezone.utc)-timedelta(hours=2))
    for printer, user, pool in (("physical-private", admin_id, "owner-pool"), ("other-private", other_id, "other-pool")):
        owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,pool_id,registry_generation,"
                      "revision,config_digest) VALUES(%s,%s,%s,1,1,%s)", (printer, user, pool, "a"*64))
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    config.save({"modules": {"server": True, "enterprise": True, "print_management": True}})
    url = "/api/production/v1/gateway/endpoints"
    with TestClient(create_app(sm=object(), printers=object())) as client:
        def call(token, method, suffix="", body=None):
            return client.request(method, url+suffix, headers={"Authorization": "Bearer "+token}, json=body)

        def preview(**binding):
            answer = call(admin, "POST", body={"review": True, **binding})
            assert answer.status_code == 200, answer.text
            return answer.json()["binding_digest"]

        assert call(legacy, "GET").status_code == 403
        assert call(legacy, "POST", body={"review": True, "printer_id": "physical-private"}).status_code == 403
        assert call(other, "POST", body={"review": True, "printer_id": "physical-private"}).status_code == 403
        digest = preview(printer_id="physical-private")
        body = {"slug": "green-printer", "display_name": "Workshop", "printer_id": "physical-private",
                "binding_digest": digest}
        for bad in ({"slug": "localhost"}, {"slug": "127.0.0.1"}, {"slug": "https://printer/"},
                    {"pool_id": "owner-pool"}, {"enabled": True}, {"password": "unexpected"}):
            refusal = call(admin, "POST", body={**body, **bad})
            assert refusal.status_code == 422, (refusal.status_code, refusal.text)
        result = call(admin, "POST", body=body)
        assert result.status_code == 201, result.text
        eid = result.json()["id"]
        assert result.json() == {"id": eid, "enabled": False, "revision": 1}
        visible = call(admin, "GET").json()["endpoints"]
        assert visible == [{"id": eid, "slug": "green-printer", "display_name": "Workshop",
                            "kind": "physical", "revision": 1, "enabled": False, "reviewed": True}]
        assert call(other, "GET").json()["endpoints"] == []
        patch = {"revision": 1, "enabled": False}
        assert call(legacy, "PATCH", "/"+eid, patch).status_code == 403
        assert call(stale, "PATCH", "/"+eid, patch).status_code == 403
        assert call(other, "PATCH", "/"+eid, patch).status_code == call(other, "PATCH", "/"+str(uuid4()), patch).status_code == 404
        # A previously qualified binding must not follow changing physical configuration.
        owner.execute("UPDATE production.gateway_endpoint SET enabled=true WHERE endpoint_id=%s", (eid,))
        owner.execute("UPDATE production.endpoint_binding SET enabled=true WHERE endpoint_id=%s", (eid,))
        assert call(admin, "GET").json()["endpoints"][0]["enabled"] is True
        owner.execute("UPDATE production.printer_profile SET registry_generation=2 WHERE printer_id='physical-private'")
        changed = call(admin, "GET").json()["endpoints"][0]
        assert changed["enabled"] is False and changed["reviewed"] is False
        assert call(admin, "PATCH", "/"+eid, {"revision": 1, "display_name": "Changed"}).status_code == 409
        assert changed["revision"] == 2
        update = call(admin, "PATCH", "/"+eid, {"revision": 2, "printer_id": "physical-private",
                                               "binding_digest": preview(printer_id="physical-private")})
        assert update.json()["revision"] == 3
        assert call(admin, "PATCH", "/"+eid, patch).status_code == 409
        owner.execute("UPDATE production.printer_profile SET pool_id='owner-pool' WHERE printer_id='other-private'")
        assert call(admin, "POST", body={"review": True, "pool_id": "owner-pool"}).status_code == 403
        owner.execute("UPDATE production.printer_profile SET pool_id='other-pool' WHERE printer_id='other-private'")
        pool_digest = preview(pool_id="owner-pool")
        update = call(admin, "PATCH", "/"+eid, {"revision": 3, "pool_id": "owner-pool", "binding_digest": pool_digest})
        assert update.json() == {"id": eid, "enabled": False, "revision": 4}
        assert call(admin, "GET").json()["endpoints"][0]["kind"] == "pool"
        assert owner.execute("SELECT count(*) FROM production.endpoint_binding WHERE endpoint_id=%s", (eid,)).fetchone() == (0,)
        owner.execute("UPDATE production.gateway_endpoint SET enabled=true WHERE endpoint_id=%s", (eid,))
        owner.execute("UPDATE production.printer_profile SET pool_id='owner-pool' WHERE printer_id='other-private'")
        owner.execute("UPDATE production.printer_profile SET pool_id='other-pool' WHERE printer_id='other-private'")
        restored_membership = call(admin, "GET").json()["endpoints"][0]
        assert restored_membership["revision"] == 5
        assert not restored_membership["reviewed"] and not restored_membership["enabled"]
        assert call(admin, "PATCH", "/"+eid, {"revision": 5, "pool_id": "owner-pool",
                                              "binding_digest": pool_digest}).status_code == 409
        assert preview(pool_id="owner-pool") != pool_digest
        private = owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision) "
                                "VALUES('inaccessible',%s,1,1) RETURNING printer_id", (no_printer_id,)).fetchone()[0]
        bound = owner.execute("INSERT INTO production.endpoint_binding(printer_id,owner_id,revision) "
                              "VALUES(%s,%s,1) RETURNING endpoint_id", (private, no_printer_id)).fetchone()[0]
        owner.execute("INSERT INTO production.gateway_endpoint(endpoint_id,owner_id,slug,display_name,kind,physical_binding_id) "
                      "VALUES(%s,%s,'private-endpoint','Private','physical',%s)", (bound, no_printer_id, bound))
        assert call(no_printer, "GET").status_code == 403
    limited = pg_role_conn("sw_service_r")
    limited.execute("SELECT ctx.begin_user(%s)", (hashlib.sha256(no_printer.encode()).digest(),))
    assert limited.execute("SELECT count(*) FROM v_self.production_gateway_endpoint").fetchone() == (0,)
    assert limited.execute("SELECT count(*) FROM v_self.production_endpoint").fetchone() == (0,)
    restricted = pg_role_conn("sw_service_w")
    restricted.execute("SELECT ctx.begin_user(%s)", (hashlib.sha256(legacy.encode()).digest(),))
    assert restricted.execute("SELECT outcome FROM api.production_configure_endpoint(%s,3,NULL,NULL,NULL,NULL,NULL)",
                              (eid,)).fetchone() == ("denied",)
    reader = pg_role_conn("sw_service_r")
    reader.execute("SELECT ctx.begin_user(%s)", (hashlib.sha256(other.encode()).digest(),))
    assert reader.execute("SELECT count(*) FROM v_self.production_gateway_endpoint").fetchone() == (0,)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        reader.execute("SELECT * FROM production.gateway_endpoint")
    web = pg_role_conn("sw_web_r")      # the web unit reads no production data: neither the view nor the table
    web.execute("SELECT ctx.begin_user(%s)", (hashlib.sha256(other.encode()).digest(),))
    for relation in ("v_self.production_gateway_endpoint", "production.gateway_endpoint"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web.execute(f"SELECT * FROM {relation}")
        web.rollback()      # a refusal aborts the transaction

def test_restored_endpoint_requires_new_review(pg_cluster, pg_db, pg_role_conn, tmp_path):
    from test_enterprise_pg_restore_scope import _dump, _release, _run, _seed_policy, _seed_user

    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    uid = "usr_eprestore001"
    _seed_user(owner, uid, "endpoint-restore")
    owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision,"
                  "config_digest) VALUES ('stored-printer',%s,1,1,%s)", (uid, "a"*64))
    eid = owner.execute("INSERT INTO production.endpoint_binding(printer_id,owner_id,revision,enabled) "
                        "VALUES ('stored-printer',%s,6,true) RETURNING endpoint_id", (uid,)).fetchone()[0]
    owner.execute("INSERT INTO production.gateway_endpoint(endpoint_id,owner_id,slug,display_name,kind,"
                  "physical_binding_id,binding_digest,revision,enabled) VALUES(%s,%s,'restored','Restored',"
                  "'physical',%s,%s,6,true)", (eid, uid, eid, "b"*64))
    owner.commit()
    _release(owner)
    dump = tmp_path / "endpoints.dump"
    _dump(pg_role_conn, dump)
    assert _run(pg_cluster, pg_db, tmp_path, dump, "restore-endpoints").ok
    owner = pg_role_conn("sw_owner")
    assert owner.execute("SELECT e.enabled,b.enabled,e.binding_digest,e.revision,b.revision "
                         "FROM production.gateway_endpoint e JOIN production.endpoint_binding b "
                         "ON b.endpoint_id=e.physical_binding_id WHERE e.endpoint_id=%s", (eid,)).fetchone() == (
                             False, False, None, 7, 7)

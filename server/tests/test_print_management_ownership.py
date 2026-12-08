"""PM-106 proofs through the role catalogue, sealed SQL context and mounted HTTP API."""
import hashlib
from uuid import UUID, uuid4

import pytest
from starlette.testclient import TestClient

from fakes.hub_settings import NATIVE
from spoolwarden import config
from spoolwarden.api import create_app
from spoolwarden.enterprise import rbac
from spoolwarden.plugins.print_management import permissions


def _login(cur, username, role):
    from test_enterprise_pg_ctx_catalog_grants import _seed_user

    uid = _seed_user(cur, username, role)
    raw = "fks_" + uuid4().hex
    digest = hashlib.sha256(raw.encode()).digest()
    cur.execute("INSERT INTO auth.session(token_hash,user_id,kind,client_type,auth_method,amr,aal,phishing_resistant,"
                "auth_time,expires_at,abs_expires_at,idle_s,sliding_s) "
                "VALUES (sha256(%s),%s,'browser','web','local',ARRAY['pwd'],1,false,now(),"
                "now()+interval '1 hour',now()+interval '8 hours',1800,0)", (digest, uid))
    return uid, raw


def _artifact(owner, uid, data, path):
    digest = hashlib.sha256(data).hexdigest()
    path.mkdir(parents=True, exist_ok=True)
    (path / digest).write_bytes(data)
    artifact = owner.execute("INSERT INTO production.artifact(owner_id,byte_length,digest) VALUES (%s,%s,%s) "
                             "RETURNING artifact_id", (uid, len(data), digest)).fetchone()[0]
    job = owner.execute("INSERT INTO production.job(owner_id,artifact_id) VALUES (%s,%s) RETURNING job_id",
                        (uid, artifact)).fetchone()[0]
    return str(artifact), str(job)


def test_grants_and_device_context(pg_role_conn):
    from test_enterprise_pg_ctx_catalog_grants import _seed_policy

    owner = pg_role_conn("sw_owner", autocommit=True)
    rows = owner.execute("SELECT r.id,f.canonical_key,g.level FROM policy.role r CROSS JOIN policy.function f "
                         "LEFT JOIN policy.role_grant g ON g.role_id=r.id AND g.scope='function' AND g.name=f.name "
                         "WHERE r.builtin AND f.canonical_key IS NOT NULL").fetchall()
    assert len(permissions.BUILTIN_LEVELS) == 36
    assert len(rows) == 36 * (len(rbac.BUILTIN_ROLES) + len(rbac.DEVICE_ROLES))
    for role, key, level in rows:
        assert rbac.effective_permissions(role)[key] == level
        if role in rbac.DEVICE_ROLES or role == "sync":
            assert level == rbac.NA
    # A device mapped to a human preset by an earlier policy has no user identity.
    with owner.cursor() as cur:
        _seed_policy(cur, device_roles={"web_role": "operator"})
    reader = pg_role_conn("sw_service_r")
    reader.execute("SELECT ctx.begin_device('web_role')")
    assert reader.execute("SELECT ctx.has('production.jobs.view',1::smallint)").fetchone() == (False,)


def test_private_job_artifact_and_stream_through_http(pg_store, pg_role_conn, tmp_path, monkeypatch):
    import asyncio
    import psycopg
    from spoolwarden.plugins.print_management import private_api
    from spoolwarden.enterprise import policy, sessions
    from test_enterprise_pg_ctx_catalog_grants import _seed_role
    from test_enterprise_pg_production import _record

    with pg_store["helper"].write.helper() as tx:
        initial = policy.load_policy(tx=tx, apply_break_glass=False)
        initial["step_up"]["production.analytics.export:RO"] = {"aal": 2, "max_age_s": 120, "min_level": 1}
        policy.save_policy(initial, tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_role(cur, "pm-manager", {"production.jobs__manage_all": 2, "production.jobs__view": 1,
                                       "production.events__view": 1})
        _seed_role(cur, "download-only", {"production.artifacts__download": 1})
        d, td = _login(cur, "download-print", "download-only")
        a, ta = _login(cur, "alice-print", "operator")
        b, tb = _login(cur, "bob-print", "viewer")
        _, tm = _login(cur, "manager-print", "pm-manager")
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    config.save({**NATIVE, "modules": {"server": True, "enterprise": True, "print_management": True}})
    path = config.paths().state / "production" / "artifacts"
    aa, ja = _artifact(owner, a, b"alice private bytes", path)
    ab, jb = _artifact(owner, b, b"bob private bytes", path)
    _, _, ea = _record(owner, "alice-private", a)
    _, _, eb = _record(owner, "bob-private", b)
    _, _, second = _record(owner, "alice-next", a)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner.execute("INSERT INTO production.job(owner_id,artifact_id) VALUES (%s,%s)", (a, ab))
    with TestClient(create_app(sm=object(), printers=object())) as client:
        def get(tok, suffix):
            return client.get("/api/production/v1/" + suffix, headers={"Authorization": "Bearer " + tok})
        session = sessions.validate_session(ta, process="service")
        assert session is not None and session["user_id"] == a
        first = get(ta, "jobs")
        assert first.status_code == 200, (first.status_code, first.text)
        assert first.json()["count"] == 1
        assert [j["id"] for j in get(ta, "jobs").json()["jobs"]] == [ja]
        assert get(tb, "jobs/" + jb).json()["artifact_id"] == ab
        for suffix in ("jobs/" + jb, "artifacts/" + ab, "artifacts/" + ab + "/download"):
            hidden = get(ta, suffix)
            missing = get(ta, suffix.replace(jb if jb in suffix else ab, str(uuid4())))
            assert (hidden.status_code, hidden.json()) == (missing.status_code, missing.json()) == (
                404, {"error": "not_found"})
        assert get(ta, "artifacts/" + aa + "/download").content == b"alice private bytes"
        assert get(tb, "artifacts/" + ab + "/download").status_code == 403
        assert get(tm, "jobs").json()["count"] == 2
        ad, _ = _artifact(owner, d, b"download-only bytes", path)
        assert get(td, "artifacts/" + ad).status_code == 403
        assert get(td, "artifacts/" + ad + "/download").content == b"download-only bytes"
        assert get(tm, "artifacts/" + ab).status_code == 200
        assert get(tm, "artifacts/" + ab + "/download").status_code == 403
        head = get(ta, "events?limit=1").json()
        assert [e["id"] for e in head["events"]] == [str(ea)]
        cursor = head["cursor"]
        assert cursor.startswith("1.")
        following = get(ta, "events?cursor=" + cursor).json()
        assert [e["id"] for e in following["events"]] == [str(second)]
        assert following["cursor"].startswith("2.")
        assert get(tb, "events?cursor=" + cursor).status_code == 409
        assert get(tm, "events?cursor=" + cursor).status_code == 409
        manager_cursor = get(tm, "events?limit=1").json()["cursor"]
        assert {e["id"] for e in get(tm, "events").json()["events"]} == {str(ea),str(eb),str(second)}
        owner.execute("UPDATE policy.role_grant SET level=0 WHERE role_id='pm-manager' AND name='production.jobs__manage_all'")
        assert get(tm, "events?cursor=" + manager_cursor).status_code == 409
        for target in (ab, str(uuid4())):
            refused = client.post("/api/production/v1/webhooks", json={"artifact_id": target},
                                  headers={"Authorization": "Bearer " + ta})
            assert refused.status_code == 404
        assert get(ta, "events?epoch=" + str(uuid4())).status_code == 409
    large, _ = _artifact(owner, d, b"A" * 65536 + b"private second block", path)
    response = private_api._download((hashlib.sha256(td.encode()).digest(), d), UUID(large))

    async def revoke_between_chunks():
        iterator = response.body_iterator
        assert await anext(iterator) == b"A" * 65536
        owner.execute("DELETE FROM auth.session WHERE user_id=%s", (d,))
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    asyncio.run(revoke_between_chunks())
    assert set(owner.execute("SELECT actor_id,artifact_id::text FROM production.artifact_access").fetchall()) == {(a, aa), (d, ad), (d, large)}


def test_custom_role_upgrade_materializes_na(pg_cluster, pg_template_db):
    from spoolwarden.enterprise.store import migrate
    from test_enterprise_pg_migrations import _fresh_owner_db

    with _fresh_owner_db(pg_cluster) as (_, owner):
        assert migrate.run_migrations(owner, to_version=10, render=False, pre_dump=False) == 10
        with owner.transaction():
            owner.execute("INSERT INTO policy.role(id,name) VALUES ('older','Older')")
            owner.execute("INSERT INTO policy.role_grant VALUES ('older','section','production',2)")
        assert migrate.run_migrations(owner, pre_dump=False) == 30
        levels = owner.execute("SELECT g.level FROM policy.role_grant g JOIN policy.function f ON f.name=g.name "
                               "WHERE g.role_id='older' AND f.canonical_key IS NOT NULL").fetchall()
        assert levels == [(0,)] * 36

"""Publishing a rule draft numbered below the rule's currently published revision is refused; what is not refused is
pinned; the check takes no second database connection, and publishes at once wait for each other (RTA-X0028)."""
from __future__ import annotations

from uuid import uuid4

# A valid shadow rule body for the publish tests (the same shape the stage 4 tests create).
_RULE_DEF = {
    "schema_version": 1,
    "mode": "shadow",
    "hard_filters": [{"field": "qualified_profile", "op": "bool", "value": True}],
    "weights": {"material_loaded": 50, "predicted_finish": 50},
}


def _rules_app(pg_role_conn, tmp_path, monkeypatch, role="administrator"):
    from test_print_management_stage4_assignment import _setup_pg_app

    owner, uid, tok, app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch, role=role)
    return owner, uid, {"Authorization": f"Bearer {tok}"}, app


def _publisher_role(pg_role_conn):
    """A custom role that may publish rules but may not view them."""
    owner = pg_role_conn("sw_owner", autocommit=True)
    role = f"rules_pub_{uuid4().hex[:8]}"
    with owner.transaction(), owner.cursor() as cur:
        cur.execute("INSERT INTO policy.role (id, name, builtin, device) VALUES (%s, %s, false, false)", (role, role))
        cur.execute("INSERT INTO policy.role_grant (role_id, scope, name, level) "
                    "VALUES (%s, 'function', 'production.rules__publish', 2)", (role,))  # the right's stored name
    return role


def _draft(client, headers, uid, logical_id=None):
    body = {"name": "ml-rule", "mode": "shadow", "owner_id": str(uid), "definition": dict(_RULE_DEF)}
    if logical_id:
        body["logical_id"] = logical_id
    res = client.post("/api/production/v1/rules", headers=headers, json=body)
    assert res.status_code == 201, res.text
    return res.json()


def _publish(client, headers, draft):
    return client.post(f"/api/production/v1/rules/{draft['rule_set_id']}/publish", headers=headers,
                       json={"expected_revision": draft["revision"]})


def _published(owner, uid):
    rows = owner.execute("SELECT logical_id::text, revision FROM production.assignment_rule_set "
                         "WHERE owner_id = %s AND status = 'published'", (uid,))
    return rows.fetchall()


def test_x0028_a_draft_older_than_a_published_revision_is_refused(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """Two drafts made from revision 1; the newer one is published first. Publishing the older one would put an older
    rule back over the newer one: it is refused with 409 stale_revision and nothing changes."""
    from starlette.testclient import TestClient

    owner, uid, headers, app = _rules_app(pg_role_conn, tmp_path, monkeypatch)
    with TestClient(app) as client:
        first = _draft(client, headers, uid)
        assert _publish(client, headers, first).status_code == 200
        logical = first["logical_id"]
        older, newer = _draft(client, headers, uid, logical), _draft(client, headers, uid, logical)
        assert (older["revision"], newer["revision"]) == (2, 3)
        assert _publish(client, headers, newer).status_code == 200

        stale = _publish(client, headers, older)
        assert (stale.status_code, stale.json()) == (409, {"error": "stale_revision"})
        assert _published(owner, uid) == [(logical, 3)]
        state = owner.execute("SELECT status FROM production.assignment_rule_set WHERE rule_set_id = %s",
                              (older["rule_set_id"],)).fetchone()[0]
        assert state == "draft"


def test_x0028_a_draft_older_than_a_superseded_revision_is_not_refused(pg_store, pg_role_conn, tmp_path,
                                                                        monkeypatch):
    """Pins today's limit: only the rule's currently published revision is compared. Revision 3 was published and then
    superseded by another rule of the same scope, so revision 2 of the first rule publishes (a later change to this
    is deliberate)."""
    from starlette.testclient import TestClient

    owner, uid, headers, app = _rules_app(pg_role_conn, tmp_path, monkeypatch)
    with TestClient(app) as client:
        first = _draft(client, headers, uid)
        logical = first["logical_id"]
        older, newer = _draft(client, headers, uid, logical), _draft(client, headers, uid, logical)
        assert _publish(client, headers, newer).status_code == 200
        other = _draft(client, headers, uid)
        assert _publish(client, headers, other).status_code == 200

        assert _publish(client, headers, older).status_code == 200
        assert _published(owner, uid) == [(logical, 2)]


def test_x0028_current_drafts_still_publish_and_a_wrong_revision_is_still_a_conflict(pg_store, pg_role_conn, tmp_path,
                                                                                     monkeypatch):
    """Guard: a draft newer than every published revision publishes (also over an unpublished older draft), and the
    old refusal for a wrong expected revision keeps its code."""
    from starlette.testclient import TestClient

    owner, uid, headers, app = _rules_app(pg_role_conn, tmp_path, monkeypatch)
    with TestClient(app) as client:
        first = _draft(client, headers, uid)
        logical = first["logical_id"]
        second = _draft(client, headers, uid, logical)
        assert _publish(client, headers, second).status_code == 200  # revision 1 was never published
        wrong = client.post(f"/api/production/v1/rules/{first['rule_set_id']}/publish", headers=headers,
                            json={"expected_revision": 5})
        assert (wrong.status_code, wrong.json()) == (409, {"error": "conflict"})
        third = _draft(client, headers, uid, logical)
        res = _publish(client, headers, third)
        assert res.status_code == 200 and res.json()["revision"] == 3
        assert _published(owner, uid) == [(logical, 3)]


def test_x0028_a_higher_numbered_draft_from_an_old_base_still_replaces_a_newer_publish(pg_store, pg_role_conn, tmp_path,
                                                                                       monkeypatch):
    """Pins today's limit: a draft records no base revision, so only revision numbers are compared. Drafts 2 and 3
    are both made from revision 1; publishing 2 and then 3 succeeds and 3 replaces 2 (a later change to this is
    deliberate and needs a stored base revision)."""
    from starlette.testclient import TestClient

    owner, uid, headers, app = _rules_app(pg_role_conn, tmp_path, monkeypatch)
    with TestClient(app) as client:
        first = _draft(client, headers, uid)
        assert _publish(client, headers, first).status_code == 200
        logical = first["logical_id"]
        two, three = _draft(client, headers, uid, logical), _draft(client, headers, uid, logical)
        assert _publish(client, headers, two).status_code == 200
        assert _publish(client, headers, three).status_code == 200
        assert _published(owner, uid) == [(logical, 3)]


def test_x0028_a_role_that_may_publish_but_not_view_rules_still_publishes(pg_store, pg_role_conn, tmp_path,
                                                                          monkeypatch):
    """The check must not change who may publish: a role with the publish right and no view right publishes as
    before, and its stale draft is still refused."""
    from starlette.testclient import TestClient

    owner, uid, headers, app = _rules_app(pg_role_conn, tmp_path, monkeypatch, role=_publisher_role(pg_role_conn))
    with TestClient(app) as client:
        assert client.get("/api/production/v1/rules", headers=headers).status_code == 403  # no view right
        first = _draft(client, headers, uid)
        logical = first["logical_id"]
        older, newer = _draft(client, headers, uid, logical), _draft(client, headers, uid, logical)
        assert _publish(client, headers, newer).status_code == 200
        stale = _publish(client, headers, older)
        assert (stale.status_code, stale.json()) == (409, {"error": "stale_revision"})
        assert _published(owner, uid) == [(logical, 3)]


def test_x0028_the_check_reads_no_rule_list(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """The check reads only the published revisions (ids, numbers, digests), never the caller's rule list with its
    definitions."""
    from starlette.testclient import TestClient
    from spoolwarden.plugins.print_management import rules_api

    def _no_list(*_a, **_kw):
        raise AssertionError("the publish check read the rule list")

    owner, uid, headers, app = _rules_app(pg_role_conn, tmp_path, monkeypatch)
    with TestClient(app) as client:
        first = _draft(client, headers, uid)
        logical = first["logical_id"]
        older, newer = _draft(client, headers, uid, logical), _draft(client, headers, uid, logical)
        monkeypatch.setattr(rules_api.production_assignment, "rules_list", _no_list)
        assert _publish(client, headers, newer).status_code == 200
        assert _publish(client, headers, older).status_code == 409
        assert _published(owner, uid) == [(logical, 3)]


def test_x0028_a_publish_needs_no_second_write_connection(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """With three other service writes open, one write connection is left: the publish and its check run on it and
    succeed as on a Hub without the check."""
    import contextlib
    import time

    from starlette.testclient import TestClient

    owner, uid, headers, app = _rules_app(pg_role_conn, tmp_path, monkeypatch)
    with TestClient(app) as client:
        draft = _draft(client, headers, uid)
        with contextlib.ExitStack() as held:
            for _ in range(3):
                held.enter_context(pg_store["service"].write.task("production_dispatch"))
            started = time.monotonic()
            res = _publish(client, headers, draft)
            took = time.monotonic() - started
        assert res.status_code == 200, res.text
        assert took < 1.5, took
        assert _published(owner, uid) == [(draft["logical_id"], 1)]


def test_x0028_four_rules_published_at_once_all_succeed(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """Four users publish their own rule at the same time and all succeed: publishes wait for each other instead of
    deadlocking on the production control row (which failed some of them with 503 on a Hub without the check too),
    and none takes a second write connection."""
    from concurrent.futures import ThreadPoolExecutor

    from starlette.testclient import TestClient
    from test_print_management_ownership import _login

    owner, uid, headers, app = _rules_app(pg_role_conn, tmp_path, monkeypatch)
    users = [(uid, headers)]
    with owner.transaction(), owner.cursor() as cur:
        for n in range(3):
            other, tok = _login(cur, f"ml-pub-{n}-{uuid4().hex[:6]}", "administrator")
            users.append((other, {"Authorization": f"Bearer {tok}"}))
    with TestClient(app) as client:
        drafts = [(_draft(client, hdr, who), hdr) for who, hdr in users]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda d: _publish(client, d[1], d[0]), drafts))
        assert [r.status_code for r in results] == [200, 200, 200, 200], [r.text for r in results]
        for (who, _hdr), (draft, _h) in zip(users, drafts):
            assert _published(owner, who) == [(draft["logical_id"], 1)]

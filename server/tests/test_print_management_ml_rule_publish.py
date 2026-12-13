"""Publishing a rule built on an older revision than one already published is refused (RTA-X0028)."""
from __future__ import annotations

# A valid shadow rule body for the publish tests (the same shape the stage 4 tests create).
_RULE_DEF = {
    "schema_version": 1,
    "mode": "shadow",
    "hard_filters": [{"field": "qualified_profile", "op": "bool", "value": True}],
    "weights": {"material_loaded": 50, "predicted_finish": 50},
}


def _rules_app(pg_role_conn, tmp_path, monkeypatch):
    from test_print_management_stage4_assignment import _setup_pg_app

    owner, uid, tok, app = _setup_pg_app(pg_role_conn, tmp_path, monkeypatch, role="administrator")
    return owner, uid, {"Authorization": f"Bearer {tok}"}, app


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


def test_x0028_a_stale_draft_stays_refused_after_the_newer_revision_is_superseded(pg_store, pg_role_conn, tmp_path,
                                                                                    monkeypatch):
    """Revision 3 was published and then superseded by another rule of the same scope: revision 2 of the first rule
    is still older than a revision that was published, so it is refused too."""
    from starlette.testclient import TestClient

    owner, uid, headers, app = _rules_app(pg_role_conn, tmp_path, monkeypatch)
    with TestClient(app) as client:
        first = _draft(client, headers, uid)
        logical = first["logical_id"]
        older, newer = _draft(client, headers, uid, logical), _draft(client, headers, uid, logical)
        assert _publish(client, headers, newer).status_code == 200
        other = _draft(client, headers, uid)
        assert _publish(client, headers, other).status_code == 200

        stale = _publish(client, headers, older)
        assert (stale.status_code, stale.json()) == (409, {"error": "stale_revision"})
        assert _published(owner, uid) == [(other["logical_id"], 1)]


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

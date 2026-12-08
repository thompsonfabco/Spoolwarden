"""Mounted manual assignment and scoped reservation reads."""
from uuid import uuid4

import pytest

from test_print_management_uploads import uploads


def _assignment():
    return {"revision":1, "attempt_id":str(uuid4()), "approval_id":str(uuid4()),
            "qualification_id":str(uuid4()), "printer_id":"fixture-printer"}


def test_reservation_routes_check_actor_and_input_before_work(uploads):
    call, db, alice, _, viewer = uploads
    plate = str(uuid4())
    path = f"plates/{plate}/assign"
    body = _assignment()
    assert call(None, "POST", path, json=body).status_code == 401
    assert call(viewer, "POST", path, json=body).status_code == 403
    assert call(viewer, "POST", f"plates/{plate}/unassign", json={
        "revision":1,"attempt_id":body["attempt_id"],"reason":"withdraw"}).status_code == 403
    assert call(viewer, "GET", "reservations").status_code == 403
    for field, value in (("grams",0),("available_g",999),("material_channels",[]),("circuit_allowed",True),
                         ("authorized",True),("owner_id","someone"),("revision",True),("attempt_id","unknown"),
                         ("qualification_id","bad"),("printer_id"," ")):
        response = call(alice, "POST", path, json={**body,field:value})
        assert response.status_code == 422, (field,response.text)
    response = call(alice, "POST", path, content=b'{"revision":1,"revision":2}',
                    headers={"Content-Type":"application/json"})
    assert response.status_code == 422
    assert call(alice, "POST", path, content=b"x"*8193).status_code == 413
    withdraw = {"revision":1,"attempt_id":body["attempt_id"],"reason":"  "}
    assert call(alice, "POST", f"plates/{plate}/unassign", json=withdraw).status_code == 422
    for suffix in ("?after=invalid","?limit=0","?limit=101","?limit=1&limit=2","?owner_id=someone"):
        assert call(alice, "GET", "reservations"+suffix).status_code == 422, suffix
    assert db.execute("SELECT count(*) FROM production.material_reservation").fetchone() == (0,)


def test_scoped_assignment_retry_commitment_and_safe_unassign(uploads, pg_store, monkeypatch):
    from decimal import Decimal
    from test_enterprise_pg_reservations import _ready_assignment
    from test_print_management_ownership import _login

    call, db, _, foreign, _ = uploads
    with db.transaction(), db.cursor() as cur:
        actor, operator = _login(cur, "assignment-owner", "operator")
    plate, body, _ = _ready_assignment(db, pg_store, actor, monkeypatch)
    scope = f"plates/{plate}"
    unknown = "plates/" + str(uuid4())
    denied = call(foreign, "POST", scope+"/assign", json=body)
    missing = call(foreign, "POST", unknown+"/assign", json=body)
    assert denied.status_code == missing.status_code == 404 and denied.json() == missing.json()
    assert call(foreign, "GET", "reservations").json()["items"] == []

    accepted = call(operator, "POST", scope+"/assign", json=body)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["attempt_id"] == body["attempt_id"]
    assert accepted.json()["plate_id"] == str(plate)
    version = accepted.json()["revision"]
    again = call(operator, "POST", scope+"/assign", json=body)
    assert again.status_code == 200 and again.json()["attempt_id"] == body["attempt_id"]
    page = call(operator, "GET", "reservations?limit=1")
    assert page.status_code == 200, page.text
    item, = page.json()["items"]
    assert item["attempt_id"] == body["attempt_id"] and item["state"] == "held"
    assert Decimal(str(item["reserved_g"])) == Decimal("148.5")
    assert Decimal(str(item["reconciled_g"])) == 0
    assert set(item) == {"reservation_id","attempt_id","channel","reserved_g","reconciled_g","state"}
    assert call(operator, "GET", "reservations?after="+item["reservation_id"]).json()["items"] == []
    assert call(foreign, "GET", "reservations").json()["items"] == []

    withdrawal = {"revision":version, "attempt_id":body["attempt_id"], "reason":"return the pre-effect commitment"}
    denied = call(foreign, "POST", scope+"/unassign", json=withdrawal)
    missing = call(foreign, "POST", unknown+"/unassign", json=withdrawal)
    assert denied.status_code == missing.status_code == 404 and denied.json() == missing.json()
    assert call(operator, "POST", scope+"/unassign", json={**withdrawal,"revision":version+1}).status_code == 409
    released = call(operator, "POST", scope+"/unassign", json=withdrawal)
    assert released.status_code == 200, released.text
    assert released.json()["attempt_id"] == body["attempt_id"] and released.json()["revision"] > version
    assert db.execute("SELECT state FROM production.material_reservation WHERE attempt_id=%s",
                      (body["attempt_id"],)).fetchall() == [("released",)]
    assert db.execute("SELECT state FROM production.execution_claim WHERE attempt_id=%s",
                      (body["attempt_id"],)).fetchall() == [("released",)]
    assert db.execute("SELECT count(*) FROM production.command_intent WHERE attempt_id=%s",
                      (body["attempt_id"],)).fetchone() == (0,)


@pytest.mark.parametrize("remaining,power,budget", [(140,700,1500), (160,1100,1000)], ids=["material", "static-circuit"])
def test_hard_assignment_hold_has_no_private_source_facts(uploads, pg_store, monkeypatch, remaining, power, budget):
    from test_enterprise_pg_reservations import _ready_assignment
    from test_print_management_ownership import _login

    call, db, _, _, _ = uploads
    with db.transaction(), db.cursor() as cur:
        actor, operator = _login(cur,"assignment-held","operator")
    plate, body, _ = _ready_assignment(db,pg_store,actor,monkeypatch,remaining=remaining,power=power,budget=budget)
    response = call(operator, "POST", f"plates/{plate}/assign", json=body)
    assert response.status_code == 409, response.text
    public = response.json()
    assert set(public) == {"error","reason_code"} and public["error"] == "held"
    assert isinstance(public["reason_code"],str) and public["reason_code"]
    assert call(operator, "GET", "reservations").json()["items"] == []
    assert db.execute("SELECT count(*) FROM production.execution_claim WHERE attempt_id=%s",
                      (body["attempt_id"],)).fetchone() == (0,)


@pytest.mark.parametrize("uploads", ["observe_only"], indirect=True)
def test_observe_only_refuses_manual_commitments(uploads):
    call, db, operator, _, _ = uploads
    body = _assignment()
    plate = str(uuid4())
    for method,path,payload in (("GET","reservations",{}),("POST",f"plates/{plate}/assign",body),
                               ("POST",f"plates/{plate}/unassign",{"revision":1,"attempt_id":body["attempt_id"],"reason":"withdraw"})):
        response = call(operator, method, path, **({"json":payload} if method == "POST" else {}))
        assert response.status_code == 503, (path,response.text)
    assert db.execute("SELECT count(*) FROM production.material_reservation").fetchone() == (0,)


def test_at082_shared_static_circuit_holds_both_printers_and_hides_foreign_details(uploads, pg_store, monkeypatch):
    from test_enterprise_pg_reservations import _ready_assignment
    from test_print_management_ownership import _login

    call, db, _, foreign, _ = uploads
    with db.transaction(), db.cursor() as cur:
        actor_a, op_a = _login(cur, "circuit-owner-a", "operator")
        actor_b, op_b = _login(cur, "circuit-owner-b", "operator")
    plate_a, body_a, _ = _ready_assignment(db, pg_store, actor_a, monkeypatch, remaining=300, power=700, budget=1000, allowance=0)
    plate_b, body_b, _ = _ready_assignment(db, pg_store, actor_b, monkeypatch, remaining=300, power=700, budget=1000, allowance=0)
    shared_circuit = db.execute("SELECT circuit_id FROM production.circuit_binding WHERE printer_id=%s",
                                (body_a["printer_id"],)).fetchone()[0]
    db.execute("INSERT INTO production.circuit_profile(circuit_id, revision, usable_budget_w, external_allowance_w, "
               "member_list_complete, reviewer_id) VALUES(%s, 2, 1000, 0, true, 'site')", (shared_circuit,))
    db.execute("UPDATE production.circuit_binding SET active=false WHERE printer_id=%s AND active",
               (body_a["printer_id"],))
    db.execute("UPDATE production.circuit_binding SET active=false WHERE printer_id=%s AND active",
               (body_b["printer_id"],))
    db.execute("INSERT INTO production.circuit_binding(circuit_id, revision, member_id, printer_id, active, max_input_w) "
               "VALUES(%s, 2, 'press', %s, true, 700), (%s, 2, 'press-b', %s, true, 700)",
               (shared_circuit, body_a["printer_id"], shared_circuit, body_b["printer_id"]))
    db.execute("UPDATE production.circuit_guard SET revision=2 WHERE circuit_id=%s", (shared_circuit,))

    # Both 700 W printers on a 1000 W static circuit must hold without dynamic headroom reuse.
    for op, plate, body in ((op_a, plate_a, body_a), (op_b, plate_b, body_b)):
        res = call(op, "POST", f"plates/{plate}/assign", json=body)
        assert res.status_code == 409, res.text
        assert res.json() == {"error": "held", "reason_code": "circuit_ineligible"}

    # Foreign-scoped caller gets 404 with no leaked printer or circuit details.
    denied = call(foreign, "POST", f"plates/{plate_a}/assign", json=body_a)
    missing = call(foreign, "POST", f"plates/{uuid4()}/assign", json=body_a)
    assert denied.status_code == missing.status_code == 404 and denied.json() == missing.json()


@pytest.mark.parametrize("mode", ["incomplete_members", "unmanaged_load", "null_max_input"])
def test_at082_circuit_completeness_and_allowance_guards_hold(uploads, pg_store, monkeypatch, mode):
    from test_enterprise_pg_reservations import _ready_assignment
    from test_print_management_ownership import _login

    call, db, _, _, _ = uploads
    with db.transaction(), db.cursor() as cur:
        actor, op = _login(cur, f"circuit-{mode}", "operator")
    allowance = 400 if mode == "unmanaged_load" else 0
    plate, body, _ = _ready_assignment(db, pg_store, actor, monkeypatch, remaining=300, power=700, budget=1000, allowance=allowance)
    circuit_id = db.execute("SELECT circuit_id FROM production.circuit_binding WHERE printer_id=%s",
                            (body["printer_id"],)).fetchone()[0]
    if mode in ("incomplete_members", "null_max_input"):
        complete = mode != "incomplete_members"
        max_input_w = None if mode == "null_max_input" else 700
        db.execute("INSERT INTO production.circuit_profile(circuit_id, revision, usable_budget_w, external_allowance_w, "
                   "member_list_complete, reviewer_id) VALUES(%s, 2, 1000, 0, %s, 'site')", (circuit_id, complete))
        db.execute("UPDATE production.circuit_binding SET active=false WHERE printer_id=%s AND active",
                   (body["printer_id"],))
        db.execute("INSERT INTO production.circuit_binding(circuit_id, revision, member_id, printer_id, active, max_input_w) "
                   "VALUES(%s, 2, 'press', %s, true, %s)", (circuit_id, body["printer_id"], max_input_w))
        db.execute("UPDATE production.circuit_guard SET revision=2 WHERE circuit_id=%s", (circuit_id,))

    res = call(op, "POST", f"plates/{plate}/assign", json=body)
    assert res.status_code == 409, res.text
    assert res.json() == {"error": "held", "reason_code": "circuit_ineligible"}


def test_color_and_material_mismatch_hold_while_normalized_hex_succeeds(uploads, pg_store, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from spoolwarden.plugins.print_management import reservations
    from spoolwarden.inventory_client import InventoryClient
    from test_enterprise_pg_reservations import _ready_assignment
    from test_print_management_ownership import _login

    call, db, _, _, _ = uploads
    with db.transaction(), db.cursor() as cur:
        actor, op = _login(cur, "material-color-check", "operator")
    plate, body, _ = _ready_assignment(db, pg_store, actor, monkeypatch, remaining=300, color_hex="#ff0000")

    # Mismatch on color_hex (review expects 000000, spool has FF0000) -> held material_unavailable.
    res_color = call(op, "POST", f"plates/{plate}/assign", json=body)
    assert res_color.status_code == 409, res_color.text
    assert res_color.json() == {"error": "held", "reason_code": "material_unavailable"}

    # Mismatch on material (spool has PLA, plate requires PETG) -> held material_unavailable.
    def pla_fetch(client, method, path, req_body=None):
        return [{"id": 7, "registered": "birth", "location": "A1", "remaining_weight": 300, "initial_weight": 1000,
                 "used_weight": 700, "archived": False, "filament": {"material": "PLA", "color_hex": "000000"}}]
    monkeypatch.setattr(InventoryClient, "_request", pla_fetch)
    res_mat = call(op, "POST", f"plates/{plate}/assign", json=body)
    assert res_mat.status_code == 409, res_mat.text
    assert res_mat.json() == {"error": "held", "reason_code": "material_unavailable"}

    # Re-review with lowercase '#00ff00' normalizes to '00FF00' and matches spool '#00ff00' -> 200 OK.
    def green_fetch(client, method, path, req_body=None):
        return [{"id": 7, "registered": "birth", "location": "A1", "remaining_weight": 300, "initial_weight": 1000,
                 "used_weight": 700, "archived": False, "filament": {"material": "PETG", "color_hex": "#00ff00"}}]
    monkeypatch.setattr(InventoryClient, "_request", green_fetch)
    row = db.execute("SELECT qualification_id,artifact_id,source_index,authority_id,authority_generation,snapshot,requirements "
                     "FROM production.material_load_review ORDER BY revision DESC LIMIT 1").fetchone()
    doc = {
        "qualification_id": str(row[0]), "artifact_id": str(row[1]), "source_index": row[2],
        "expected_revision": 1, "authority": row[3], "generation": row[4], "snapshot": row[5],
        "channels": [{"channel": 0, "spool_id": "7", "marker": "birth", "slot": "A1", "location": "A1",
                      "color": "black", "color_hex": "#00ff00", "uncertainty_g": 0}],
        "requirements": row[6], "reviewer": "color-tech", "evidence": "normalized-hex",
        "valid_until": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    with db.transaction(), db.cursor() as cur:
        reservations.review(cur, doc)
    assert call(op, "POST", f"plates/{plate}/assign", json=body).status_code == 200


def test_color_optional_hex_and_hex_only_channel_validation(uploads, pg_store, monkeypatch):
    from spoolwarden.inventory_client import InventoryClient
    from test_enterprise_pg_reservations import _ready_assignment
    from test_print_management_ownership import _login

    call, db, _, _, _ = uploads
    with db.transaction(), db.cursor() as cur:
        actor, op = _login(cur, "color-optional-hex", "operator")

    # (a) Job channel with "color": "black" and review with "color": "black" omitting optional "color_hex" succeeds.
    plate_a, body_a, _ = _ready_assignment(
        db, pg_store, actor, monkeypatch, remaining=300,
        material_channels=[{"channel": 0, "material": "PETG", "color": "black",
                            "estimated_print_g": 120, "estimated_purge_g": 15}],
        review_channels=[{"channel": 0, "spool_id": "7", "marker": "birth", "slot": "A1",
                          "location": "A1", "color": "black", "uncertainty_g": 0}],
    )
    assert call(op, "POST", f"plates/{plate_a}/assign", json=body_a).status_code == 200
    unassigned_a = call(
        op,
        "POST",
        f"plates/{plate_a}/unassign",
        json={"attempt_id": body_a["attempt_id"], "revision": 2, "reason": "done with part a"},
    )
    assert unassigned_a.status_code == 200, unassigned_a.text

    # (b) Job channel with "color_hex" only (without "color") holds on mismatch and succeeds on normalized "#000000".
    plate_b, body_b, _ = _ready_assignment(
        db, pg_store, actor, monkeypatch, remaining=300, color_hex="#ff0000",
        material_channels=[{"channel": 0, "material": "PETG", "color_hex": "#000000",
                            "estimated_print_g": 120, "estimated_purge_g": 15}],
        review_channels=[{"channel": 0, "spool_id": "7", "marker": "birth", "slot": "A1",
                          "location": "A1", "color": "black", "color_hex": "000000", "uncertainty_g": 0}],
    )
    held = call(op, "POST", f"plates/{plate_b}/assign", json=body_b)
    assert held.status_code == 409, held.text
    assert held.json() == {"error": "held", "reason_code": "material_unavailable"}

    def black_fetch(client, method, path, req_body=None):
        return [{"id": 7, "registered": "birth", "location": "A1", "remaining_weight": 300, "initial_weight": 1000,
                 "used_weight": 700, "archived": False, "filament": {"material": "PETG", "color_hex": "#000000"}}]
    monkeypatch.setattr(InventoryClient, "_request", black_fetch)
    resp = call(op, "POST", f"plates/{plate_b}/assign", json=body_b)
    assert resp.status_code == 200, resp.text


def test_drain_mode_blocks_assign_but_allows_unassign_and_reads(uploads, pg_store, monkeypatch):
    from spoolwarden import config
    from test_enterprise_pg_reservations import _ready_assignment
    from test_print_management_ownership import _login

    call, db, _, _, _ = uploads
    with db.transaction(), db.cursor() as cur:
        actor, op = _login(cur, "drain-reservations", "operator")
    plate, body, _ = _ready_assignment(db, pg_store, actor, monkeypatch, remaining=300)
    assigned = call(op, "POST", f"plates/{plate}/assign", json=body)
    assert assigned.status_code == 200, assigned.text
    version = assigned.json()["revision"]

    cfg = config.load_raw()
    cfg["print_management"]["draining"] = True
    config.save(cfg)

    assert call(op, "POST", f"plates/{plate}/assign", json=body).status_code == 503
    assert call(op, "GET", "reservations").status_code == 200
    assert call(op, "POST", f"plates/{plate}/unassign", json={
        "revision": version, "attempt_id": body["attempt_id"], "reason": "drain release"}).status_code == 200
    assert db.execute("SELECT count(*) FROM production.command_intent").fetchone() == (0,)

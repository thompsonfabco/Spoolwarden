"""The workshop view prices scoped PostgreSQL facts against their exact source occurrence."""
import datetime as dt
import hashlib
import uuid

import enterprise_seal

from spoolwarden import analytics
from spoolwarden.enterprise import policy, rbac, store, users, workshop
from spoolwarden.enterprise.store.repos.events import append_via_api
from test_enterprise_users_sessions import enterprise_env  # noqa: F401


def test_workshop_costs_follow_occurrences_exact_reversals_and_scoped_centers(enterprise_env, monkeypatch):
    config = policy.load_policy()
    config["toggles"].update(multiuser_login=True, local_accounts=True, rbac=True)
    policy.save_policy(config)
    rbac.create_role("cost_reader", "Cost reader", sections={"analytics": rbac.RO, "spools": rbac.RO})
    credentials = []
    for name, role in (("wsadmin", "administrator"), ("wsfirst", "cost_reader"), ("wssecond", "cost_reader")):
        account = users.create_user(name, role, password="test-workshop-password-357")
        token, _ = enterprise_seal.mint_test_session(account)
        credentials.append((token, account["id"]))
    admin, first, second = credentials

    def select_center(owner, name):
        center = str(uuid.uuid4())
        workshop.request(*admin, {"action": "center", "id": center, "department": "Studio",
                                 "project": name, "members": [owner[1]]})
        assert workshop.request(*owner, {"action": "choose", "id": center})["selected"] == center

    select_center(first, "Fixtures")
    select_center(second, "Models")
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    old = now - dt.timedelta(days=92)
    original = now - dt.timedelta(days=4)
    later = original + dt.timedelta(hours=1)
    transferred = original + dt.timedelta(days=1)
    offset = dt.timezone(dt.timedelta(hours=-5, minutes=-30))
    prices = []

    def emit(kind, identity, at, *, owner=None, happened=None, price=None, mass="10.1", entry_id="shared-id"):
        generation, spool, birth = identity
        data = {"inventory_authority": generation, "spool": spool, "spool_registered": birth}
        if happened is not None:
            data.update(entry=entry_id, printer="bench", ended=happened.astimezone(offset).isoformat(), grams=mass)
        db = store.get("service")
        handle = db.write.user(hashlib.sha256(owner[0].encode()).digest()) if owner else db.write.task("maintenance")
        with handle as opened:
            tx = opened[0] if owner else opened
            subject = ("printer", "bench", "Bench") if happened is not None else ("spool", spool, "Spool")
            assert append_via_api(tx, at=at, kind=kind, severity="info", subject=subject,
                                  actor=("user" if owner else "service", "", ""), data=data)
        if price is not None:
            prices.append({"id": entry_id, "spool_id": int(spool), "inventory_authority": generation,
                           "spool_registered": birth, "ended": happened.astimezone(offset).isoformat(),
                           "at": at.isoformat(), "grams": float(mass), "price_amount": price, "price_weight_g": 100,
                           "price_currency": "EUR"})

    monkeypatch.setattr(analytics, "_collect_entries", lambda days, pid, **kw: [(pid, "Bench", row) for row in prices])
    ids = [("one", "1", "first birth"), ("one", "2", "first birth"), ("one", "1", "second birth"), ("two", "1", "first birth")]
    for identity in ids:
        emit("spool.loaded", identity, original - dt.timedelta(hours=2), owner=first)
    emit("spool.returned", ids[0], transferred, owner=first)
    emit("spool.loaded", ids[0], transferred + dt.timedelta(minutes=1), owner=second)
    for identity, price in zip(ids, (10, 20, 30, 40)):
        emit("usage.recorded", identity, now, happened=original, price=price)
    prices.append({**prices[0], "grams": 7, "price_amount": 500})  # Different recorded mass cannot supply this price.
    emit("usage.recorded", ids[0], now, happened=later, price=50)
    emit("usage.undone", ids[0], now, happened=later)
    emit("usage.recorded", ids[0], now, happened=old, price=600)
    emit("usage.recorded", ids[0], now, happened=transferred + dt.timedelta(hours=2), price=70)
    emit("usage.recorded", ids[1], now, happened=original + dt.timedelta(minutes=30), entry_id="duplicate-price", price=80)
    prices.append({**prices[-1], "price_amount": 90})

    def check(owner, project, entries, mass, euro, unpriced):
        row, = workshop.request(*owner)["usage"]
        assert row["person"] == owner[1] and row["project"] == project
        assert (row["entries"], row["known_grams"], row["grams"], row["unpriced"]) == (entries, entries, mass, unpriced)
        assert row["costs"] == {"EUR": euro}

    check(first, "Fixtures", 5, "50.5", "10.1", 1)
    check(second, "Models", 1, "10.1", "7.07", 0)
    assert {r["project"] for r in workshop.request(*admin)["usage"]} == {"Fixtures", "Models"}

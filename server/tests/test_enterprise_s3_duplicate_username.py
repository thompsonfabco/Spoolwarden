"""Server wave 3, auth group: adding a user whose name is taken gives a typed conflict on the username field, with no
database text (RTA-X0389)."""
from __future__ import annotations

import pytest

from spoolwarden.enterprise.store.errors import ConstraintViolation
from spoolwarden.helper import _auth_users
from spoolwarden.helper.protocol import Refused

# the database's own text for a taken username, which the caller must never see
RAW = 'duplicate key value violates unique constraint "{}" DETAIL: Key (username_key)=(rta27admin) already exists.'


def _create(monkeypatch, constraint):
    def taken(_req):
        raise ConstraintViolation(RAW.format(constraint), sqlstate="23505", constraint=constraint)

    monkeypatch.setattr(_auth_users, "_user_create", taken)
    monkeypatch.setattr(_auth_users.demo, "stop", lambda: None)
    with pytest.raises(Refused) as e:
        _auth_users._enterprise_user_op({"action": "create", "username": "rta27admin", "password": "x"})
    return e.value


def test_x0389_a_taken_username_is_a_conflict_on_the_username_field(monkeypatch):
    e = _create(monkeypatch, "app_user_username_key_uq")
    assert e.status == 409 and e.extra.get("field") == "username" and e.extra.get("code") == "username_taken"
    assert "duplicate key" not in e.message and "constraint" not in e.message and "rta27admin" in e.message


def test_x0389_a_taken_directory_identity_is_a_conflict_without_database_text(monkeypatch):
    e = _create(monkeypatch, "app_user_federated_uq")
    assert e.status == 409 and e.extra.get("code") == "account_exists"
    assert "duplicate key" not in e.message and "constraint" not in e.message


def test_x0389_other_constraint_refusals_keep_their_answer(monkeypatch):
    def bad(_req):
        raise ConstraintViolation("value too long", sqlstate="22001")

    monkeypatch.setattr(_auth_users, "_user_create", bad)
    monkeypatch.setattr(_auth_users.demo, "stop", lambda: None)
    with pytest.raises(Refused) as e:
        _auth_users._enterprise_user_op({"action": "create", "username": "x"})
    assert e.value.status == 400

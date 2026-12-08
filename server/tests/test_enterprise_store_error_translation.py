"""Store errors are raised at the statement that caused them, inside the transaction (§8.4).

A driver IntegrityError on `tx.cur.execute` arrives at the call as ConstraintViolation, so a caller inside the
transaction can catch it; a caller that goes on recovers through `Tx.savepoint()`; an error nobody catches still
rolls the whole transaction back.
"""
from __future__ import annotations

import pytest

from spoolwarden.enterprise import rbac
from spoolwarden.enterprise.store import ConstraintViolation, StoreError, Tx
from spoolwarden.enterprise.store.repos import roles as roles_repo


class _FakeIntegrityError(Exception):
    __module__ = "psycopg.errors"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.sqlstate = "23505"
        self.diag = type("Diag", (), {"constraint_name": "role_pkey"})()


class _RaisingCursor:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute(self, sql_text: str, params: object = None) -> None:
        self.executed.append(sql_text)
        if sql_text.startswith("INSERT"):
            raise _FakeIntegrityError("duplicate key value violates unique constraint \"role_pkey\"")


def _create(tx: Tx, role_id: str):
    return roles_repo.create_role(
        tx,
        role_id=role_id,
        name=role_id,
        sections=rbac._normalize_sections(None),
        functions=rbac._normalize_functions(None),
    )


def test_the_tx_cursor_translates_at_the_call():
    raw = _RaisingCursor()
    tx = Tx(raw, read_only=False, context_kind="task")
    with pytest.raises(ConstraintViolation) as caught:
        tx.cur.execute("INSERT INTO policy.role (id) VALUES ('x')")
    assert caught.value.sqlstate == "23505"
    assert caught.value.constraint == "role_pkey"
    assert isinstance(caught.value.__cause__, _FakeIntegrityError)
    assert Tx(tx.cur, read_only=False, context_kind="task").cur is tx.cur


def test_the_savepoint_helper_rolls_back_to_itself_and_reraises():
    raw = _RaisingCursor()
    tx = Tx(raw, read_only=False, context_kind="task")
    with pytest.raises(ConstraintViolation):
        with tx.savepoint():
            tx.cur.execute("INSERT INTO policy.role (id) VALUES ('x')")
    with tx.savepoint():
        tx.cur.execute("SELECT 1")
    assert raw.executed == [
        "SAVEPOINT sw_sp",
        "INSERT INTO policy.role (id) VALUES ('x')",
        "ROLLBACK TO SAVEPOINT sw_sp",
        "RELEASE SAVEPOINT sw_sp",
        "SAVEPOINT sw_sp",
        "SELECT 1",
        "RELEASE SAVEPOINT sw_sp",
    ]


def test_an_integrity_error_arrives_as_constraint_violation_at_the_call(pg_store):
    import psycopg

    with pytest.raises(ConstraintViolation):
        with pg_store["helper"].write.helper() as tx:
            _create(tx, "tx-dup")
            with pytest.raises(ConstraintViolation) as caught:
                _create(tx, "tx-dup")
            assert caught.value.sqlstate == "23505"
            assert isinstance(caught.value.__cause__, psycopg.errors.IntegrityError)
            # without a savepoint PostgreSQL holds the transaction aborted: the next statement is refused too
            with pytest.raises(StoreError):
                roles_repo.get_role(tx, "tx-dup")
            raise ConstraintViolation("leave the aborted transaction")


def test_a_caller_recovers_through_the_savepoint_helper(pg_store):
    with pg_store["helper"].write.helper() as tx:
        _create(tx, "tx-kept")
        with pytest.raises(ConstraintViolation):
            with tx.savepoint():
                _create(tx, "tx-kept")
        assert roles_repo.get_role(tx, "tx-kept") is not None
        _create(tx, "tx-after")
    with pg_store["helper"].write.helper() as tx:
        assert roles_repo.get_role(tx, "tx-kept") is not None
        assert roles_repo.get_role(tx, "tx-after") is not None


def test_an_uncaught_error_still_rolls_the_transaction_back(pg_store):
    with pytest.raises(ConstraintViolation):
        with pg_store["helper"].write.helper() as tx:
            _create(tx, "tx-gone")
            _create(tx, "tx-gone")
    with pg_store["helper"].write.helper() as tx:
        assert roles_repo.get_role(tx, "tx-gone") is None

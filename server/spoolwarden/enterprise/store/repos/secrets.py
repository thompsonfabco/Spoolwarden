"""PostgreSQL repository for encrypted configuration secrets and master-key rotation."""
from __future__ import annotations

from typing import TYPE_CHECKING, Callable

from . import _can_select

if TYPE_CHECKING:
    from ..tx import Tx


def get_config_secret(tx: Tx, name: str) -> str | None:
    """Fetch an encrypted config secret via direct SELECT (HR) or api.config_secret_get (W, task 'directory')."""
    if _can_select(tx, "policy.config_secret"):
        tx.cur.execute(
            "SELECT value_enc FROM policy.config_secret WHERE name = %s",
            (name,),
        )
    else:
        tx.cur.execute("SELECT api.config_secret_get(%s)", (name,))
    row = tx.cur.fetchone()
    if row is None or row[0] is None or str(row[0]).startswith("enc:v1:="):   # set aside (secrets_store.ASIDE)
        return None
    return str(row[0])


def set_config_secret(tx: Tx, name: str, value_enc: str, updated_by: str) -> None:
    """Upsert an encrypted configuration secret. Handle: HW."""
    tx.cur.execute(
        "INSERT INTO policy.config_secret (name, value_enc, updated_at, updated_by) "
        "VALUES (%s, %s, now(), %s) "
        "ON CONFLICT (name) DO UPDATE "
        "SET value_enc = EXCLUDED.value_enc, "
        "    updated_at = EXCLUDED.updated_at, "
        "    updated_by = EXCLUDED.updated_by",
        (name, value_enc, updated_by),
    )


def delete_config_secret(tx: Tx, name: str) -> bool:
    """Delete a configuration secret by name. Handle: HW."""
    tx.cur.execute("DELETE FROM policy.config_secret WHERE name = %s", (name,))
    return tx.cur.rowcount > 0


def _has_sealed(tx: Tx) -> bool:
    tx.cur.execute("SELECT to_regclass('ops.sealed_secret') IS NOT NULL")
    return bool(tx.cur.fetchone()[0])


def sealed_names(tx: Tx) -> dict[str, str]:
    """Each value of `ops.sealed_secret` with the name it is bound to (repos.forms.Sealed). Handle: HR / HW."""
    if not _has_sealed(tx):
        return {}
    tx.cur.execute("SELECT value_enc, store, key FROM ops.sealed_secret")
    return {str(value): f"sealed:{store}:{key}" for value, store, key in tx.cur.fetchall()}


def lock_encrypted(tx: Tx) -> None:
    """Hold `policy.config_secret` against other writers until `tx` ends (a save, a rotation's finish). The ACME
    account key (`ops.acme_account`) is the service's to write (api.acme_account_put), so it is not locked here.
    Handle: HW."""
    tx.cur.execute("LOCK TABLE policy.config_secret IN SHARE ROW EXCLUSIVE MODE")
    if _has_sealed(tx):
        tx.cur.execute("LOCK TABLE ops.sealed_secret IN SHARE ROW EXCLUSIVE MODE")


def list_encrypted(tx: Tx) -> list[str]:
    """Every stored ciphertext the master key protects (policy.config_secret, ops.acme_account). Handle: HR / HW."""
    tx.cur.execute("SELECT value_enc FROM policy.config_secret")
    out = [str(r[0]) for r in tx.cur.fetchall()]
    tx.cur.execute("SELECT key_enc FROM ops.acme_account")
    out.extend(str(r[0]) for r in tx.cur.fetchall())
    out.extend(sealed_names(tx))
    return out


def rotate_all_encrypted(
    tx: Tx,
    reencrypt_fn: Callable[[str], str],
    updated_by: str,
) -> int:
    """Re-encrypt every policy.config_secret and ops.acme_account key in one transaction. Handle: HW."""
    rotated = 0

    tx.cur.execute(
        "SELECT name, value_enc FROM policy.config_secret ORDER BY name ASC FOR UPDATE"
    )
    for name, old_enc in tx.cur.fetchall():
        new_enc = reencrypt_fn(str(old_enc))
        tx.cur.execute(
            "UPDATE policy.config_secret "
            "SET value_enc = %s, updated_at = now(), updated_by = %s "
            "WHERE name = %s",
            (new_enc, updated_by, name),
        )
        rotated += 1

    tx.cur.execute(
        "SELECT directory_url, key_enc FROM ops.acme_account ORDER BY directory_url ASC FOR UPDATE"
    )
    for directory_url, old_key in tx.cur.fetchall():
        new_key = reencrypt_fn(str(old_key))
        tx.cur.execute(
            "UPDATE ops.acme_account SET key_enc = %s WHERE directory_url = %s",
            (new_key, directory_url),
        )
        rotated += 1

    if _has_sealed(tx):
        tx.cur.execute("SELECT store, key, value_enc FROM ops.sealed_secret ORDER BY store, key FOR UPDATE")
        for store, key, old_value in tx.cur.fetchall():
            tx.cur.execute(
                "UPDATE ops.sealed_secret SET value_enc = %s, updated_at = now(), updated_by = %s "
                "WHERE store = %s AND key = %s",
                (reencrypt_fn(str(old_value)), updated_by, store, key),
            )
            rotated += 1

    return rotated

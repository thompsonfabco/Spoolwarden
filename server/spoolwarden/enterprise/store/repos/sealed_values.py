"""PostgreSQL statements for every value the master key protects (`enterprise key-start-anew`, `key-import`)."""
from __future__ import annotations

from typing import Any


def rows(cur: Any) -> list[tuple[str, str, str, str, tuple]]:
    """(kind, name bound into the value, value as stored, statement that writes another value there, that statement's
    values after the new one) of every sealed value, on a root (helper) cursor."""
    out: list[tuple[str, str, str, str, tuple]] = []
    cur.execute("SELECT name, value_enc FROM policy.config_secret ORDER BY name")
    out += [(str(n), str(n), str(v), "UPDATE policy.config_secret SET value_enc = %s WHERE name = %s", (n,))
            for n, v in cur.fetchall()]
    cur.execute("SELECT directory_url, key_enc FROM ops.acme_account ORDER BY directory_url")
    out += [("acme", "acme_account_key", str(v),
             "UPDATE ops.acme_account SET key_enc = %s WHERE directory_url = %s", (u,)) for u, v in cur.fetchall()]
    cur.execute("SELECT to_regclass('ops.sealed_secret') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute("SELECT store, key, value_enc FROM ops.sealed_secret ORDER BY store, key")
        out += [(str(s), f"sealed:{s}:{k}", str(v),
                 "UPDATE ops.sealed_secret SET value_enc = %s WHERE store = %s AND key = %s", (s, k))
                for s, k, v in cur.fetchall()]
    return out


def count_stored_like(cur: Any, like: str) -> int:
    """How many values of `ops.sealed_secret` begin as `like` says."""
    cur.execute("SELECT count(*) FROM ops.sealed_secret WHERE value_enc LIKE %s", (like,))
    return cur.fetchone()[0]


def count_config_like(cur: Any, like: str) -> int:
    """The same for `policy.config_secret`, which only the helper role reads directly."""
    cur.execute("SELECT count(*) FROM policy.config_secret WHERE value_enc LIKE %s", (like,))
    return cur.fetchone()[0]


def stored_values(cur: Any) -> list[tuple[str, str]]:
    """(name bound into the value, value as stored) of each value of `ops.sealed_secret`."""
    cur.execute("SELECT store, key, value_enc FROM ops.sealed_secret ORDER BY store, key")
    return [(f"sealed:{s}:{k}", str(v)) for s, k, v in cur.fetchall()]


def config_value(cur: Any, name: str) -> str:
    """One stored configuration secret as the service role gets it (task "directory"); "" when there is none."""
    cur.execute("SELECT api.config_secret_get(%s)", (name,))
    return str(cur.fetchone()[0] or "")


def local_password_admins(cur: Any) -> int:
    """Active local administrators who can sign in with a password."""
    cur.execute(
        "SELECT count(*) FROM identity.app_user u WHERE u.role_id = 'administrator' AND u.source = 'local' "
        "AND u.active AND EXISTS (SELECT 1 FROM identity.credential c WHERE c.user_id = u.id "
        "AND c.type = 'password' AND c.state = 'active')")
    return cur.fetchone()[0]

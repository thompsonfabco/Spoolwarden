"""The connector's OAuth state in PostgreSQL (C29): devices.connector_client, devices.connector_token and, for the
client secrets, `ops.sealed_secret` (sealed with the key derived for the web unit).

The shape is the one `web.auth.Store` keeps: `clients`, `codes`, `access`, `refresh` and `used`, each a dict. A change
removes and adds single entries in one transaction; a code or refresh token is removed only once."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from . import forms

KINDS = {"codes": "code", "access": "access", "refresh": "refresh", "used": "used"}  # state name -> stored kind
SINGLE_USE = ("codes", "refresh")  # removing one that is gone refuses the whole change
CLIENTS = forms.Records("devices.connector_client", ("client_id",), json_columns=("metadata",))  # registrations
TOKENS = forms.Records("devices.connector_token", ("token_hash",), json_columns=("body",))  # codes and tokens
SECRETS = forms.Sealed("C29")  # client secrets, by client id


class AlreadyUsed(Exception):
    """A code or refresh token the change takes away is gone: another request used it."""


def state(tx: Any, *, secrets: bool = True) -> dict[str, dict[str, Any]]:
    """Everything that has not expired. `secrets=False`: clients without their secret (status only counts)."""
    out: dict[str, dict[str, Any]] = {name: {} for name in ("clients", *KINDS)}
    sealed = set(SECRETS.keys(tx)) if secrets else set()
    for row in CLIENTS.rows(tx):
        client = dict(row["metadata"])
        if row["client_id"] in sealed:
            secret = SECRETS.get(tx, row["client_id"])
            if secret is None:      # set aside: without it the client is not one, and connects again
                continue
            client["client_secret"] = secret
        out["clients"][row["client_id"]] = client
    names = {kind: name for name, kind in KINDS.items()}
    now = datetime.now(timezone.utc)
    for row in TOKENS.rows(tx):
        if row["expires_at"] is None or row["expires_at"] > now:
            out[names[row["kind"]]][row["token_hash"]] = row["body"]
    return out


def change(tx: Any, put: dict[str, dict[str, Any]], remove: dict[str, list[str]], *, actor: str,
           revocation: bool = False) -> None:
    """Remove, then add or replace. AlreadyUsed leaves the caller's transaction to be rolled back. `revocation`: an
    entry that is gone already is no AlreadyUsed."""
    for name, keys in remove.items():
        for key in keys:
            if name == "clients":
                CLIENTS.delete(tx, {"client_id": key})
                SECRETS.delete(tx, key)
            elif not TOKENS.delete(tx, {"token_hash": key, "kind": KINDS[name]}) and name in SINGLE_USE and not revocation:
                raise AlreadyUsed(name)
    tx.cur.execute("DELETE FROM devices.connector_token WHERE expires_at <= now()")
    for name, entries in put.items():
        for key, entry in entries.items():
            if name == "clients":
                metadata = {k: v for k, v in entry.items() if k != "client_secret"}
                CLIENTS.put(tx, {"client_id": key, "metadata": metadata})
                if entry.get("client_secret"):
                    SECRETS.put(tx, key, entry["client_secret"], actor=actor)
                else:
                    SECRETS.delete(tx, key)
            else:
                expires = entry.get("expires_at")
                TOKENS.put(tx, {"token_hash": key, "kind": KINDS[name], "client_id": entry["client_id"],
                                "expires_at": datetime.fromtimestamp(expires, timezone.utc) if expires else None,
                                "body": entry})

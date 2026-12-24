"""A master key that is lost for good (D785): what was sealed with it is set aside, never removed, so that
`key-import` of the old key, should it be found, still opens it. A set-aside value reads as not stored; saving it
again replaces it."""
from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .. import datastore_mode
from . import secrets_store

log = logging.getLogger("spoolwarden.enterprise.key_anew")     # this module's log
Opener = Callable[[str, str], bool]     # whether a stored value (name, value) opens with a key

# each kind of sealed value: what cannot be opened any more, and what the owner does about it
KINDS = {
    "ldap_bind_pw": ("LDAP sign-in: the bind password", "enter it again, then switch LDAP sign-in on"),
    "oidc_client_secret": ("OpenID sign-in: the client secret", "enter it again, then switch OpenID sign-in on"),
    "saml_sp_key": ("SAML sign-in: the Hub's key", "make a new key and certificate, register the certificate at the "
                    "identity provider, then switch SAML sign-in on"),
    "saml_sp_cert": ("SAML sign-in: the Hub's certificate", "made again with the key"),
    "ca_bundle": ("the CA certificates of your own for LDAP, OpenID and SIEM", "upload them again"),
    "siem_webhook_secret": ("SIEM export: the webhook secret", "enter it again; until then events are sent unsigned"),
    "acme": ("the account at the certificate authority (ACME)", "nothing: it is registered again"),
    "S04": ("printer access codes and API keys", "enter each printer's again"),
    "O16": ("push notifications of browsers and phones", "switch notifications on again on each one"),
    "O17": ("the signing key of push notifications", "nothing: a new one is made"),
    "O20": ("signing keys of webhook rules", "make each rule again and give the receiver its new key"),
    "O42": ("signing secrets of print management webhooks", "make each subscription again"),
    "C15": ("weigh station requests that were waiting", "send them again"),
    "C29": ("sign-ins of connectors (Claude)", "connect each one again"),
    "S08": ("the key of the photo reading service", "enter it again"),
    "S09": ("the token of the local label reader", "set it again: sudo spoolwarden local-intake token"),
    "S26": ("the GitHub token", "enter it again"),
}


@dataclass(frozen=True)
class Row:
    """One sealed value where it is stored."""
    kind: str       # key of KINDS
    name: str       # the name bound into the value
    value: str      # as stored, set aside or not
    sql: str        # the statement that writes another value in its place
    where: tuple    # that statement's values after the new one


def rows(cur: Any) -> list[Row]:
    """Every value the master key protects, on a root (helper) cursor."""
    out: list[Row] = []
    cur.execute("SELECT name, value_enc FROM policy.config_secret ORDER BY name")
    out += [Row(str(n), str(n), str(v), "UPDATE policy.config_secret SET value_enc = %s WHERE name = %s", (n,))
            for n, v in cur.fetchall()]
    cur.execute("SELECT directory_url, key_enc FROM ops.acme_account ORDER BY directory_url")
    out += [Row("acme", "acme_account_key", str(v), "UPDATE ops.acme_account SET key_enc = %s WHERE directory_url = %s",
                (u,)) for u, v in cur.fetchall()]
    cur.execute("SELECT to_regclass('ops.sealed_secret') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute("SELECT store, key, value_enc FROM ops.sealed_secret ORDER BY store, key")
        out += [Row(str(s), f"sealed:{s}:{k}", str(v),
                    "UPDATE ops.sealed_secret SET value_enc = %s WHERE store = %s AND key = %s", (s, k))
                for s, k, v in cur.fetchall()]
    return out


def mark(cur: Any, kept: Opener | None) -> int:
    """Set aside every value that `kept` (name, value) does not open (None: every value). How many are set aside now."""
    count = 0
    for row in rows(cur):
        if kept is not None and kept(row.name, row.value):
            continue
        count += 1
        if not secrets_store.set_aside(row.value):
            cur.execute(row.sql, (secrets_store.put_aside(row.value), *row.where))
    return count


def reseal(cur: Any, kek: bytes, current: bytes | None) -> None:
    """key-import: when the imported key `kek` opens something here, every value ends up under it. A set-aside value
    it opens is taken back; one that only the `current` key opens (entered again since) is sealed anew; nothing else
    is touched. Running it again changes nothing."""
    found = rows(cur)
    if not any(secrets_store.opens_value(kek, row.name, row.value) for row in found):
        return
    for row in found:
        new = secrets_store.resealed(kek, row.name, row.value, current)
        if new is not None:
            cur.execute(row.sql, (new, *row.where))


def status_rows() -> list[dict[str, str]]:
    """The Checks row that says values wait to be entered again; none when there are none, or it cannot be told."""
    from ..station.page import catalogue_text
    try:
        count = _count_set_aside()
    except Exception as exc:  # noqa: BLE001 - a status view never fails because one row could not be built
        log.debug("set-aside secrets were not counted (%s)", type(exc).__name__)
        return []
    if not count:
        return []
    return [{"state": "info", "key": "hub.secrets-set-aside",
             "text": catalogue_text("ent_secrets_set_aside", "Stored secrets from before the Hub got a new master key "
                                    "cannot be opened: {count}. Enter them again.", count=str(count)),
             "fix": catalogue_text("ent_secrets_set_aside_fix", "Enter sign-in and integration secrets, printer codes "
                                   "and tokens again. If the old key is found: sudo {command} enterprise key-import "
                                   "FILE")}]


def _count_set_aside() -> int:
    """Values set aside that only the owner can put back. The certificate account and the push signing key are made
    again by the Hub, so they are not counted."""
    from . import store
    if datastore_mode.windows() or not store.conninfo.database_xml_path().is_file():
        return 0
    stored = "SELECT count(*) FROM ops.sealed_secret WHERE value_enc LIKE %s"
    like = secrets_store.ASIDE + "%"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        with store.get("helper").read.helper() as tx:
            tx.cur.execute("SELECT count(*) FROM policy.config_secret WHERE value_enc LIKE %s", (like,))
            config_count = tx.cur.fetchone()[0]
            tx.cur.execute(stored, (like,))
            return config_count + tx.cur.fetchone()[0]
    with store.get("service").write.task("directory") as tx:
        config_count = 0
        for name in sorted(secrets_store.CONFIG_SECRET_NAMES):
            tx.cur.execute("SELECT api.config_secret_get(%s)", (name,))
            config_count += secrets_store.set_aside(str(tx.cur.fetchone()[0] or ""))
        tx.cur.execute(stored, (like,))
        return config_count + tx.cur.fetchone()[0]

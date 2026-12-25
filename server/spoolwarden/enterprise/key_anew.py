"""A master key that is lost for good (D785): what was sealed with it is set aside, never removed, so that
`key-import` of the old key, should it be found, still opens it. A set-aside value reads as not stored; saving it
again replaces it."""
from __future__ import annotations

import logging
import os
import re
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
    from .store.repos import sealed_values
    return [Row(*one) for one in sealed_values.rows(cur)]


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


# Sealed values nobody enters again, so they never count as waiting: push subscriptions and their signing key, and
# connector sign-ins, are made new under other names or by themselves.
_NEVER_ENTERED = ("sealed:O16:", "sealed:O17:", "sealed:C29:")


def switch_off_webhooks(tx: Any, kept: Opener | None) -> int:
    """Switch off each webhook rule whose signing key is (about to be) set aside, and stop its unsent deliveries: it
    cannot sign, so it says it is off until it is saved again, which makes a new key. How many were switched off."""
    from .store.repos import webhook_outbox
    off = 0
    for row in rows(tx.cur):
        if row.kind != "O20" or (kept is not None and kept(row.name, row.value)
                                 and not secrets_store.set_aside(row.value)):
            continue
        rid = row.where[1]
        rule = webhook_outbox.rule(tx, rid)
        if rule and rule["enabled"]:
            webhook_outbox.disable_rule(tx, rid)
            webhook_outbox.revoke_pending(tx, rid)
            off += 1
    return off


def reseal(cur: Any, kek: bytes, current: bytes | None) -> None:
    """key-import: every value the imported key `kek` or the `current` one opens ends up under `kek`. A set-aside
    value either opens is taken back; one that neither opens stays as it is. Running it again changes nothing."""
    for row in rows(cur):
        new = secrets_store.resealed(kek, row.name, row.value, current)
        if new is not None:
            cur.execute(row.sql, (new, *row.where))


def status_word() -> str:
    """Root, for `status` run as the service user, who cannot open the credential: the key's state and the three
    counts of `_count` as one word, as in "ok:0:0:0". Nothing of the key is in it."""
    try:
        counts = _count()
    except Exception as exc:  # noqa: BLE001 - as in status_rows: the state is still told
        log.debug("the stored secrets were not counted (%s)", type(exc).__name__)
        counts = (0, 0, 0)
    return ":".join([secrets_store.key_state() or "ok", *map(str, counts)])


def _from_word(word: str) -> tuple[str, tuple[int, int, int]] | None:
    """What `status_word` said: (the key's state, the counts); None for anything else."""
    found = re.fullmatch(r"(ok|stops|missing):(\d+):(\d+):(\d+)", word)
    if found is None:
        return None
    state, waiting, openable, unopened = found.groups()
    return "" if state == "ok" else state, (int(waiting), int(openable), int(unopened))


def status_rows(word: str | None = None) -> list[dict[str, str]]:
    """The Checks rows of the master key: it is missing or cannot be used; stored values it does not open; values
    that wait to be entered again. None when there is nothing to say, or it cannot be told. `word`: `status_word` as
    root gave it, for a process that cannot look itself."""
    from ..station.page import catalogue_text
    out: list[dict[str, str]] = []      # the rows, in the order they are shown

    def row(state: str, key: str, text: str, fix: str) -> None:
        out.append({"state": state, "key": key, "text": text, "fix": fix})
    try:
        seen = _from_word(word) if word else None
        lost = seen[0] if seen else secrets_store.key_state()
        if lost == "stops":
            row("fail", "hub.master-key", catalogue_text(
                "ent_master_key_stops", "The Hub's master key is missing or cannot be used: the Hub will not start "
                "again without it."), fix=catalogue_text(
                "ent_master_key_stops_fix", "sudo {command} enterprise key-import FILE puts it back. If it is lost "
                "for good: sudo {command} enterprise key-start-anew"))
        elif lost:
            row("fail", "hub.master-key", catalogue_text(
                "ent_master_key_missing", "The Hub's master key is missing: what is sealed with it cannot be opened."),
                fix=catalogue_text(
                "ent_master_key_missing_fix", "sudo {command} enterprise key-import FILE puts it back. If it is lost "
                "for good: sudo {command} enterprise key-start-anew"))
        waiting, openable, unopened = seen[1] if seen else _count()
    except Exception as exc:  # noqa: BLE001 - a status view never fails because one row could not be built
        log.debug("the stored secrets were not counted (%s)", type(exc).__name__)
        return out
    if unopened:
        row("fail", "hub.secrets-unopened", catalogue_text(
            "ent_secrets_unopened", "Stored secrets that the Hub's master key does not open: {count}.",
            count=str(unopened)), fix=catalogue_text(
            "ent_secrets_unopened_fix", "Import the key they were sealed with: sudo {command} enterprise key-import "
            "FILE. If it is lost for good: sudo {command} enterprise key-start-anew, then enter them again."))
    if openable:
        row("info", "hub.secrets-openable", catalogue_text(
            "ent_secrets_openable", "Stored secrets are set aside although the Hub's master key opens them: {count}.",
            count=str(openable)), fix=catalogue_text(
            "ent_secrets_openable_fix", "Bring them back: sudo {command} enterprise key-export --out FILE, then sudo "
            "{command} enterprise key-import FILE"))
    if waiting:
        row("info", "hub.secrets-set-aside", catalogue_text(
            "ent_secrets_set_aside", "Stored secrets from before the Hub got a new master key cannot be opened: "
            "{count}. Enter them again.", count=str(waiting)), fix=catalogue_text(
            "ent_secrets_set_aside_fix", "Enter sign-in and integration secrets, printer codes and tokens again. If "
            "the old key is found: sudo {command} enterprise key-import FILE"))
    return out


def _count() -> tuple[int, int, int]:
    """(set aside and not opened by the key in use, set aside though it opens, not set aside and not opened). The
    certificate account does not count as waiting: the Hub makes it again. Nor do push and connector rows, or the
    keys of webhook rules that are switched off."""
    from . import store
    if datastore_mode.windows() or not store.conninfo.database_xml_path().is_file():
        return 0, 0, 0
    from .store.repos import sealed_values, webhook_outbox
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        with store.get("helper").read.helper() as tx:
            found = [(r.name, r.value) for r in rows(tx.cur)]
            off = {f"sealed:O20:{rid}" for rid in webhook_outbox.disabled_ids(tx)}
    else:
        with store.get("service").write.task("directory") as tx:
            found = [(name, sealed_values.config_value(tx.cur, name))
                     for name in sorted(secrets_store.CONFIG_SECRET_NAMES)]
            found += sealed_values.stored_values(tx.cur)
            off = {f"sealed:O20:{rid}" for rid in webhook_outbox.disabled_ids(tx)}
    found = [(name, value) for name, value in found if value.startswith(secrets_store.ENC_PREFIX)]
    opens = secrets_store.key_opens_here() if found else None     # None: nothing to try them with
    waiting = openable = unopened = 0
    for name, value in found:
        opened = opens is not None and opens(name, value)
        if secrets_store.set_aside(value):
            openable += opened
            waiting += not (opened or name == "acme_account_key" or name.startswith(_NEVER_ENTERED) or name in off)
        else:
            unopened += opens is not None and not opened
    return waiting, openable, unopened

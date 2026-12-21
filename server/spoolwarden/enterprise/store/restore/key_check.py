"""The enterprise master key a restore needs (D540). The key is in no backup, so the archive's sealed secrets open only
on a Hub that was given it with `enterprise key-import`. `check_key` runs before the first write and compares the
archive's fingerprint; `check_key_opens` runs on the loaded scratch database, before the swap, and opens every sealed
value. For a key that is lost for good, inside `without_sealed_secrets` the second one removes them all instead
(lost_key)."""
from __future__ import annotations

import contextlib
import hmac
from types import SimpleNamespace
from typing import Iterator

from ... import secrets_store
from ..repos import secrets as secrets_repo
from ..types import DumpManifest
from .journal import Refused

# the tables that hold values sealed with the master key, and what the owner sets up again when they are removed
_SEALED = (
    ("policy.config_secret", "the sign-in and integration secrets: LDAP bind password, SAML key and certificate, "
     "OpenID client secret, CA bundle and SIEM webhook secret"),
    ("ops.acme_account", "the account at the certificate authority (ACME): it is registered again"),
    ("ops.sealed_secret", "printer access codes and API keys, push notifications of each browser and phone, webhook "
     "signing keys, connector sign-ins and the other stored tokens"),
)
# removed with their secrets: without its sealed endpoint a subscription would still be listed as one that works
_DEAD_WITHOUT_SECRETS = ("delivery.push_subscription",)
_IMPORT = ("Put the master key of the Hub the backup is from in place with `sudo spoolwarden enterprise key-import "
           "FILE` (the file `enterprise key-export` wrote there), then start the restore again. If that key is lost "
           "for good: `restore --without-sealed-secrets`.")      # the way on, part of each refusal
_without = False    # set while the owner's confirmed choice to restore without the sealed secrets is in force


@contextlib.contextmanager
def without_sealed_secrets() -> Iterator[None]:
    """Only the command enters this, after the owner typed the confirmation."""
    global _without
    _without = True
    try:
        yield
    finally:
        _without = False


def lost_kinds(manifest: DumpManifest) -> list[str]:
    """What a restore without the sealed secrets leaves to set up again, by the archive's row counts."""
    return [text for table, text in _SEALED if manifest.row_counts.get(table)]


def check_key(manifest: DumpManifest) -> None:
    """Before the first write. An archive without a fingerprint and without sealed rows needs no key."""
    if _without or not (manifest.key_fingerprint or lost_kinds(manifest)):
        return
    try:
        here = secrets_store.key_fingerprint()
    except secrets_store.SecretsError:
        raise Refused("key", f"This Hub has no enterprise master key; nothing was changed. {_IMPORT}") from None
    if manifest.key_fingerprint and not hmac.compare_digest(manifest.key_fingerprint, here):
        raise Refused("key", f"This Hub's enterprise master key is not the one of the backup; nothing was changed. "
                      f"{_IMPORT}")


def check_key_opens(scratch_conn, manifest: DumpManifest) -> None:
    """After the load, before the swap, on root's connection to the scratch database."""
    with scratch_conn.transaction(), scratch_conn.cursor() as cur:
        if _without:
            from . import lost_key      # root's restore only: it loads the policy and MFA modules

            lost_key.remove(cur, [*_DEAD_WITHOUT_SECRETS, *(table for table, _text in _SEALED)])
            return
        tx = SimpleNamespace(cur=cur)
        sealed = secrets_repo.sealed_names(tx)
        values = secrets_repo.list_encrypted(tx)
        if not values:
            return
        try:
            kek = secrets_store._load_or_create_kek(create=False)
        except secrets_store.SecretsError:
            raise Refused("key", f"This Hub has no enterprise master key; the Hub was not changed. {_IMPORT}") from None
        closed = sum(not secrets_store._opens_with(kek, value, sealed) for value in values)
        if closed:
            raise Refused("key", f"{closed} of the backup's {len(values)} stored secrets do not open with this Hub's "
                          f"enterprise master key; the Hub was not changed. {_IMPORT}")

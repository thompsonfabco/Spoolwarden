"""`enterprise key-start-anew` (D785): a new master key for a Hub whose old one is lost for good. It lists what cannot
be opened any more, asks for a typed word, sets those values aside, writes an event and makes the key."""
from __future__ import annotations

import os
from collections import Counter

from .. import apply, datastore_mode, output
from ..enterprise import key_anew, secrets_store
from . import context
from .common import _err_line

WORD = "new-key"        # what the owner types to go on; there is no --yes for this command
_NEEDS_ADMIN = (        # said when no local administrator with a password could sign in
    "No local administrator with a password can sign in. Afterwards make one: sudo spoolwarden enterprise "
    "create-admin USERNAME and switch local sign-in on: sudo spoolwarden enterprise enable-local-accounts")


def start_anew(args) -> int:
    """The command. Every refusal changes nothing; a run that was cut off is run again."""
    broken = secrets_store.key_unusable()      # a key that cannot be used is started anew like a lost one
    present = secrets_store.key_here() and not broken      # it stays; what it does not open is set aside
    from ..enterprise.store import conninfo
    database = os.path.lexists(conninfo.database_xml_path())
    if not database and datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG:
        _err_line("database.xml is missing on a Hub whose data is in PostgreSQL; nothing was changed")
        return output.FAILED
    cut = secrets_store.unfinished_key_opens()     # None: no rotation was cut off
    kept = secrets_store.key_opens_here() if present else cut
    found, admin = [], True             # the values that cannot be opened; whether an administrator can sign in
    if database:
        try:
            found, total, admin = _survey(kept, present)
        except Exception as e:  # noqa: BLE001 - whatever keeps the database from answering
            _err_line(f"The database does not answer ({type(e).__name__}), so nothing was changed. See to it "
                      "(sudo spoolwarden enterprise db status, or db start), then run this again.")
            return output.FAILED
        if cut is not None and total and not found:
            _err_line("A key rotation is unfinished and can still be ended; nothing was changed. Run: sudo "
                      "spoolwarden enterprise rotate-master-key")
            return output.FAILED
    if present and (kept is None or not found):
        _err_line("This Hub has a master key that opens all that is stored, so nothing is started anew; nothing was "
                  "changed. If an earlier run was cut off, finish it with: sudo spoolwarden features apply")
        return output.FAILED
    _say(found, admin, present)
    stop = output.confirm(f"Type {WORD} to go on:", word=WORD, doing="starting anew without the old master key",
                          rerun=context._sudo_command("sudo spoolwarden enterprise key-start-anew"), yes_flag=False)
    if stop is not None:
        return stop
    try:
        if broken:
            secrets_store.keep_unusable_key()
        if database:
            _set_aside(kept)
        if not present:
            _new_key(kept)
    except Exception as e:  # noqa: BLE001 - said, and the run can be repeated
        _err_line(f"{e if isinstance(e, secrets_store.SecretsError) else type(e).__name__}; run this command again")
        return output.FAILED
    if present:
        output.emit({"started_anew": False, "set_aside": len(found)})
        output.result(f"Set aside: {len(found)}. The master key stays. Enter them again."
                      + (" A key rotation is unfinished; end it: sudo spoolwarden enterprise rotate-master-key"
                         if cut is not None else ""))
        return 0
    if not database:
        from .enterprise_ops import _enterprise_audit
        _enterprise_audit("enterprise.policy_changed", {"setting": "master_key", "state": "started_anew"})
    try:
        apply.refresh_enterprise_key_mode()
    except (secrets_store.SecretsError, apply.ApplyError, OSError) as e:
        _err_line(f"{e}. The new key is made; finish with: sudo spoolwarden features apply")
        return output.FAILED
    output.emit({"started_anew": True, "set_aside": len(found)})
    output.result("A new master key is in place. Write a copy of it away now: sudo spoolwarden enterprise key-export "
                  "--out FILE. Then finish the Hub: sudo spoolwarden features apply")
    return 0


def _survey(kept: key_anew.Opener | None, present: bool) -> tuple[list[str], int, bool]:
    """(kind of each value that cannot be opened, how many values there are, whether a local administrator with a
    password can sign in)."""
    from ..enterprise import policy
    from ..enterprise.store import get as get_store
    from ..enterprise.store.repos import sealed_values

    with get_store("helper").write.helper() as tx:
        values = key_anew.rows(tx.cur)
        # with the key staying, what an earlier run set aside is done with
        found = [r.kind for r in values if (kept is None or not kept(r.name, r.value))
                 and not (present and secrets_store.set_aside(r.value))]
        toggles = policy.load_policy(tx=tx, apply_break_glass=False).get("toggles") or {}
        admin = True
        if toggles.get("multiuser_login"):
            admin = bool(toggles.get("local_accounts")) and sealed_values.local_password_admins(tx.cur) > 0
        return found, len(values), admin


def _say(found: list[str], admin: bool, present: bool) -> None:
    """What the owner loses and has to do, before the word is asked: kinds and counts, never a value."""
    output.out(("This sets aside what the Hub's master key does not open; the key itself stays. Use it only when the "
                "key that sealed those is lost for good: " if present else
                "This gives the Hub a new master key without the old one. Use it only when the old key is lost for good: ")
               + "if you have a key-export file, run `sudo spoolwarden enterprise key-import FILE` instead.")
    if not found:
        output.out("No stored secret is affected.")
    else:
        output.out("These stored secrets cannot be opened any more (how many, and what to do):")
        for kind, count in Counter(found).items():
            what, todo = key_anew.KINDS.get(kind, (kind, "enter it again"))
            output.out(f"  {count}  {what}: {todo}")
        output.out("They are kept as they are, so a key-import of the old key later still opens them. Ways to sign in "
                   "that need one of them, and webhook rules whose signing key is among them, are switched off, their "
                   "settings kept.")
    output.out("Unused pairing codes stop working. Accounts, passwords, second factors, passkeys, paired devices, "
               "spools, history and backups are not touched.")
    if not admin:
        output.out(_NEEDS_ADMIN)


def _set_aside(kept: key_anew.Opener | None) -> None:
    """One transaction: the values set aside, the sign-in providers and webhook rules that need one switched off, one
    event."""
    from ..enterprise.store import get as get_store
    from ..enterprise.store.repos import policy as policy_repo, secrets as secrets_repo, webhook_outbox
    from ..enterprise.store.restore import lost_key
    from .enterprise_ops import _queue_enterprise_event

    with get_store("helper").write.helper() as tx:
        policy_repo.lock_saves(tx)
        webhook_outbox.lock_rules(tx)    # before the sealed values, in the order a rule save takes them
        secrets_repo.lock_encrypted(tx)
        kinds = {r.kind for r in key_anew.rows(tx.cur) if kept is None or not kept(r.name, r.value)}
        rules_off = key_anew.switch_off_webhooks(tx, kept)
        count = key_anew.mark(tx.cur, kept)
        lost_key._switch_off(tx.cur, kinds, actor="cli",
                             reason="new master key without the old one: sign-in providers off")
        _queue_enterprise_event(tx, "enterprise.policy_changed", {"setting": "master_key", "state": "started_anew",
                                                                  "changes": f"set aside: {count}" + (f"; webhook rules off: {rules_off}"
                                                                            if rules_off else "")})


def _new_key(kept: key_anew.Opener | None) -> None:
    """The key file of the new key: the unfinished rotation's, when something already opens only with it, else a new
    one. Apply moves it where `key-mode` keeps it."""
    from ..enterprise.store import conninfo
    from ..enterprise.store import get as get_store

    use = False     # whether a stored value needs the rotation's key
    if kept is not None and os.path.lexists(conninfo.database_xml_path()):
        with get_store("helper").write.helper() as tx:
            use = any(kept(r.name, r.value) for r in key_anew.rows(tx.cur))
    secrets_store.write_anew_key(keep_unfinished=use)

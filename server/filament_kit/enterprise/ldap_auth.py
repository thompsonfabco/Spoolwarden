"""LDAP / Active Directory authentication and connection testing (lazy `ldap3` import)."""
from __future__ import annotations

import datetime as dt
import json
import logging
import secrets
import ssl
from dataclasses import dataclass
from urllib.parse import urlparse

from .. import demo

log = logging.getLogger(__name__)

LDAP_SYNC_SNAPSHOT_NOTE = "ldap_sync_pending_gone"
LDAP_SYNC_SNAPSHOT_TTL_S = 3600


class LdapError(Exception):
    """Raised when LDAP configuration, connection, or authentication fails."""


@dataclass(frozen=True)
class StoppedSyncSnapshot:
    """Authoritative snapshot of gone-entry user IDs captured when the LDAP sync share guard stops a pass (F-070)."""

    snapshot_id: str
    server: str
    checked_count: int
    gone_user_ids: tuple[str, ...]
    created_at: dt.datetime
    expires_at: dt.datetime


def get_ldap_secrets() -> tuple[str, str]:
    """Read and decrypt `(ldap_bind_pw, ca_bundle)` via helper read (when root) or `store.write.task('directory')`."""
    from . import secrets_store
    from .auth import helper_client
    from .store import get as get_store
    from .store.repos import secrets as secrets_repo

    if helper_client.root_process():
        with get_store("helper").read.helper() as tx:
            bind_enc = secrets_repo.get_config_secret(tx, "ldap_bind_pw")
            ca_enc = secrets_repo.get_config_secret(tx, "ca_bundle")
    else:
        st = get_store("service")
        if st.write is None:
            return "", ""
        with st.write.task("directory") as tx:
            bind_enc = secrets_repo.get_config_secret(tx, "ldap_bind_pw")
            ca_enc = secrets_repo.get_config_secret(tx, "ca_bundle")
    bind_pw = secrets_store.decrypt_secret("ldap_bind_pw", bind_enc) if bind_enc else ""
    ca_pem = secrets_store.decrypt_secret("ca_bundle", ca_enc) if ca_enc else ""
    return bind_pw, ca_pem


def save_stopped_sync_snapshot(
    server: str,
    checked_count: int,
    gone_user_ids: list[str] | tuple[str, ...],
    *,
    ttl_s: int = LDAP_SYNC_SNAPSHOT_TTL_S,
) -> StoppedSyncSnapshot:
    """Persist the exact stopped-pass gone-user snapshot in `ops.note` so confirm removes only those accounts."""
    from .auth import helper_client
    from .store import get as get_store
    from .store.repos import ops as ops_repo

    now = dt.datetime.now(dt.timezone.utc)
    expires = now + dt.timedelta(seconds=max(60, int(ttl_s)))
    unique_ids = tuple(dict.fromkeys(str(uid).strip() for uid in gone_user_ids if str(uid).strip()))
    snap = StoppedSyncSnapshot(
        snapshot_id=f"lsnap_{secrets.token_hex(12)}",
        server=str(server or "").strip(),
        checked_count=max(0, int(checked_count)),
        gone_user_ids=unique_ids,
        created_at=now,
        expires_at=expires,
    )
    payload = json.dumps(
        {
            "snapshot_id": snap.snapshot_id,
            "server": snap.server,
            "checked_count": snap.checked_count,
            "gone_user_ids": list(snap.gone_user_ids),
            "created_at": snap.created_at.isoformat(),
            "expires_at": snap.expires_at.isoformat(),
        },
        separators=(",", ":"),
    )
    if helper_client.root_process():
        st = get_store("helper")
        if st.write is None:
            raise LdapError("Enterprise store write handle is unavailable for LDAP sync snapshot")
        with st.write.helper() as tx:
            ops_repo.note_set(tx, LDAP_SYNC_SNAPSHOT_NOTE, payload)
    else:
        st = get_store("service")
        if st.write is None:
            raise LdapError("Enterprise store write handle is unavailable for LDAP sync snapshot")
        with st.write.task("ldap_sync") as tx:
            ops_repo.note_set(tx, LDAP_SYNC_SNAPSHOT_NOTE, payload)
    return snap


def load_stopped_sync_snapshot(*, server: str = "") -> StoppedSyncSnapshot | None:
    """Load the pending stopped-pass snapshot from `ops.note`, returning None if absent, expired, or mismatched."""
    from .auth import helper_client
    from .store import get as get_store
    from .store.repos import ops as ops_repo

    if helper_client.root_process():
        with get_store("helper").read.helper() as tx:
            note = ops_repo.note_get(tx, LDAP_SYNC_SNAPSHOT_NOTE)
    else:
        with get_store("service").read.task("status") as tx:
            note = ops_repo.note_get(tx, LDAP_SYNC_SNAPSHOT_NOTE)
    if note is None or not note[1]:
        return None
    try:
        raw = json.loads(note[1])
        if not isinstance(raw, dict):
            return None
        created = dt.datetime.fromisoformat(str(raw["created_at"]))
        expires = dt.datetime.fromisoformat(str(raw["expires_at"]))
        if created.tzinfo is None:
            created = created.replace(tzinfo=dt.timezone.utc)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=dt.timezone.utc)
        snap = StoppedSyncSnapshot(
            snapshot_id=str(raw["snapshot_id"]),
            server=str(raw.get("server") or ""),
            checked_count=int(raw.get("checked_count") or 0),
            gone_user_ids=tuple(str(x) for x in (raw.get("gone_user_ids") or []) if str(x).strip()),
            created_at=created,
            expires_at=expires,
        )
    except (ValueError, KeyError, TypeError):
        return None
    now = dt.datetime.now(dt.timezone.utc)
    if expires <= now:
        return None
    if server and snap.server and snap.server != server.strip():
        return None
    return snap


def clear_stopped_sync_snapshot() -> None:
    """Clear the stored stopped-pass snapshot after confirmation or a clean sync pass."""
    from .auth import helper_client
    from .store import get as get_store
    from .store.repos import ops as ops_repo

    if helper_client.root_process():
        st = get_store("helper")
        if st.write is None:
            return
        with st.write.helper() as tx:
            ops_repo.note_set(tx, LDAP_SYNC_SNAPSHOT_NOTE, "")
        return
    st = get_store("service")
    if st.write is None:
        return
    with st.write.task("ldap_sync") as tx:
        ops_repo.note_set(tx, LDAP_SYNC_SNAPSHOT_NOTE, "")


def confirm_targets(
    snapshot: StoppedSyncSnapshot,
    current_gone_ids: list[str] | tuple[str, ...] | set[str] | None = None,
    *,
    expected_snapshot_id: str = "",
    now: dt.datetime | None = None,
) -> tuple[str, ...]:
    """Return the bounded user IDs eligible for removal when confirming a stopped LDAP sync pass (F-070).

    Confirm carries the stopped pass's snapshot and NEVER removes accounts outside `snapshot.gone_user_ids`,
    even if a subsequent directory outage hides additional accounts.
    """
    check_now = now if now is not None else dt.datetime.now(dt.timezone.utc)
    if snapshot.expires_at <= check_now:
        raise LdapError("Stopped LDAP sync snapshot has expired; run a fresh sync pass before confirming")
    if expected_snapshot_id and snapshot.snapshot_id != expected_snapshot_id:
        raise LdapError("LDAP sync snapshot ID mismatch; review the latest stopped pass before confirming")
    if current_gone_ids is None:
        return snapshot.gone_user_ids
    live_gone = {str(uid) for uid in current_gone_ids}
    return tuple(uid for uid in snapshot.gone_user_ids if uid in live_gone)


def _escape_filter_chars(value: str) -> str:
    """Escape RFC 4515 LDAP search filter special characters."""
    out: list[str] = []
    for ch in value:
        if ch == "\\":
            out.append(r"\5c")
        elif ch == "*":
            out.append(r"\2a")
        elif ch == "(":
            out.append(r"\28")
        elif ch == ")":
            out.append(r"\29")
        elif ch == "\x00":
            out.append(r"\00")
        else:
            out.append(ch)
    return "".join(out)


def _import_ldap3():
    try:
        import ldap3
        from ldap3.core.exceptions import LDAPException
        return ldap3, LDAPException
    except ImportError as exc:
        raise LdapError("ldap3 package is not installed") from exc


def _check_host(host: str) -> None:
    """The LDAP server's host meets the one egress filter (egress.refused_address, P10) before ldap3 sees it: this
    machine, link-local, multicast and metadata addresses are refused in any spelling. No loopback exception: a
    directory on the Hub itself is reached by its own name, as any other."""
    from . import egress
    low = (host or "").strip().lower().rstrip(".")
    if low == "localhost" or low.endswith(".localhost"):
        raise LdapError(f"LDAP server {host!r} is this machine (loopback), which enterprise egress may not reach")
    try:
        ip = egress.literal_address(low)
    except ValueError:
        raise LdapError(f"LDAP server {host!r} is not a host name or address") from None
    why = egress.refused_address(ip) if ip is not None else None
    if why:
        raise LdapError(f"LDAP server {host!r} is a {why} address, which enterprise egress may not reach")


def server_identity(cfg: dict) -> str:
    """The directory an LDAP account belongs to, `ldap:<host>` of the configured URL ("" when none is set): an
    account is keyed on `(source, issuer, subject)` with this issuer and its DN, so another directory reusing a DN
    never lands on it."""
    host = (urlparse((cfg.get("url") or "").strip()).hostname or "").strip().lower().rstrip(".")
    return f"ldap:{host}" if host else ""


# The LDAP settings that decide where the stored bind password is sent and how the server is checked.
TARGET_FIELDS = ("url", "verify_tls", "starttls", "bind_dn")


def retargets(saved: dict, changes: dict) -> bool:
    """Whether `changes` point LDAP at another server, TLS setting or bind DN than `saved` (F-071): the stored bind
    password then goes nowhere until it is typed again. The one rule of the page's ldap_save and ldap_test and the root
    helper's enterprise_policy_set. A value of the wrong type counts as a change (fail closed)."""
    for key in TARGET_FIELDS:
        new = changes.get(key)
        if new is None:
            continue
        old = saved.get(key)
        if key == "verify_tls":
            old = bool(True if old is None else old)
        elif key == "starttls":
            old = bool(old)
        else:
            old = str(old or "").strip()
            new = new.strip() if isinstance(new, str) else new
        if new != old:
            return True
    return False


# The only search answer that says an entry is gone (RFC 4511 noSuchObject); every other non-zero code is a failure.
_NO_SUCH_OBJECT = 32


def _result_code(conn, returned) -> int:
    """The directory's result code of the last operation; without a result (a stand-in connection) the return value
    decides. ldap3 does not raise on a non-success answer (`raise_exceptions` is off), so every search is checked."""
    res = getattr(conn, "result", None)
    if isinstance(res, dict) and res.get("result") is not None:
        try:
            return int(res["result"])
        except (TypeError, ValueError):
            return -1
    return 0 if returned is not False else -1


def _search(conn, **kw) -> list:
    """Run one search and return its entries; any answer but success (busy, unavailable, time or size limit,
    insufficient access, a referral) raises LdapError, so a failed search never reads as "no such entry"."""
    code = _result_code(conn, conn.search(**kw))
    if code != 0:
        raise LdapError(f"LDAP search failed (result {code})")
    return list(conn.entries)


def _entry_at_dn(ldap3, conn, dn: str, attrs: list[str]):
    """The entry stored under `dn` (a base search), or None only when the directory answers noSuchObject."""
    returned = conn.search(search_base=dn, search_filter="(objectClass=*)", attributes=attrs,
                           search_scope="BASE")
    code = _result_code(conn, returned)
    if code == _NO_SUCH_OBJECT:
        return None
    if code != 0:
        raise LdapError(f"LDAP search failed (result {code})")
    entries = [e for e in list(conn.entries) if _normalize_dn(str(e.entry_dn or "")) == _normalize_dn(dn)]
    if len(entries) != 1:
        raise LdapError("LDAP base search did not return the stored entry")
    return entries[0]


def _build_server(ldap3, cfg: dict, ca_pem: str = ""):
    url = (cfg.get("url") or "").strip()
    if not url:
        raise LdapError("LDAP server URL is not configured")
    parsed = urlparse(url)
    use_ssl = parsed.scheme.lower() == "ldaps"
    starttls = bool(cfg.get("starttls", False))
    allow_insecure = bool(cfg.get("allow_insecure_ldap", False))
    host = (parsed.hostname or "").strip()
    _check_host(host)
    if not use_ssl and not starttls and not allow_insecure:
        raise LdapError("LDAP requires LDAPS or StartTLS")
    verify_tls = bool(cfg.get("verify_tls", True))
    # The certificate must name the configured host: ldap3 compares against `valid_names` explicitly.
    tls = ldap3.Tls(
        validate=ssl.CERT_REQUIRED if verify_tls else ssl.CERT_NONE,
        ca_certs_data=ca_pem.strip() or None,
        valid_names=[host] if host else None,
    )
    from . import egress
    return egress.ldap_server(ldap3, url, use_ssl=use_ssl, tls=tls, get_info=ldap3.NONE), use_ssl


def _open_connection(
    ldap3,
    server,
    use_ssl: bool,
    starttls: bool,
    bind_dn: str = "",
    bind_pw: str = "",
    *,
    allow_insecure: bool = False,
):
    if not use_ssl and not starttls:
        if not allow_insecure:
            raise LdapError("LDAP requires LDAPS or StartTLS")
        log.warning("LDAP connection is using cleartext ldap:// without StartTLS")
    # Referrals are never followed: a referral would send the bind credentials to another server.
    kwargs: dict = {"auto_bind": False, "auto_referrals": False}
    if bind_dn:
        kwargs["user"] = bind_dn
        kwargs["password"] = bind_pw
    from . import egress
    conn = egress.ldap_connection(ldap3, server, **kwargs)
    conn.open()
    if starttls and not use_ssl:
        if not conn.start_tls():
            conn.unbind()
            raise LdapError("LDAP StartTLS negotiation failed")
    if not conn.bind():
        conn.unbind()
        raise LdapError("LDAP bind failed")
    return conn


def _entry_attr(entry, name: str) -> list[str]:
    try:
        attr = entry[name]
    except Exception:
        return []
    val = getattr(attr, "values", None)
    if val is None:
        raw = getattr(attr, "value", None)
        return [str(raw)] if raw is not None else []
    return [str(v) for v in val if v is not None]


def _resolve_groups(conn, entry, user_dn: str, base_dn: str, cfg: dict) -> list[str]:
    group_attr = (cfg.get("group_attr") or "memberOf").strip()
    groups = _entry_attr(entry, group_attr)
    if not cfg.get("nested_groups") or not user_dn:
        return groups

    escaped_dn = _escape_filter_chars(user_dn)
    nested_filter = f"(member:1.2.840.113556.1.4.1941:={escaped_dn})"
    nested = _search(conn, search_base=base_dn, search_filter=nested_filter, attributes=["cn", "distinguishedName"])
    seen = set(groups)
    for g_entry in nested:
        for val in _entry_attr(g_entry, "distinguishedName") or _entry_attr(g_entry, "cn"):
            if val not in seen:
                seen.add(val)
                groups.append(val)
        dn_val = str(getattr(g_entry, "entry_dn", "") or "").strip()
        if dn_val and dn_val not in seen:
            seen.add(dn_val)
            groups.append(dn_val)
    return groups


def authenticate_ldap(
    username: str,
    password: str,
    cfg: dict,
    bind_pw: str = "",
    ca_pem: str = "",
    before_bind=None,
) -> dict:
    """Authenticate a user via LDAP service bind -> search -> user re-bind -> group mapping.

    `before_bind(user_dn)` runs once the entry is resolved and before its password is tried; it may raise (the
    caller's lockout on the resolved entry) to stop the attempt.
    """
    demo.stop()
    clean_user = (username or "").strip()
    if not clean_user or not password:
        raise LdapError("Username and password are required")

    ldap3, LDAPException = _import_ldap3()
    server, use_ssl = _build_server(ldap3, cfg, ca_pem=ca_pem)
    starttls = bool(cfg.get("starttls", False))
    allow_insecure = bool(cfg.get("allow_insecure_ldap", False))
    bind_dn = (cfg.get("bind_dn") or "").strip()
    base_dn = (cfg.get("base_dn") or "").strip()
    if not base_dn:
        raise LdapError("LDAP base_dn is not configured")

    user_filter_tpl = cfg.get("user_filter") or "(&(objectClass=person)(uid={username}))"
    search_filter = user_filter_tpl.replace("{username}", _escape_filter_chars(clean_user))
    group_attr = (cfg.get("group_attr") or "memberOf").strip()
    attrs = list(dict.fromkeys([group_attr, "uid", "cn", "displayName", "mail"]))

    try:
        conn = _open_connection(
            ldap3,
            server,
            use_ssl,
            starttls,
            bind_dn=bind_dn,
            bind_pw=bind_pw,
            allow_insecure=allow_insecure,
        )
        try:
            entries = _search(conn, search_base=base_dn, search_filter=search_filter, attributes=attrs)
            if not entries:
                log.warning("LDAP authentication failed for %r: user not found", clean_user)
                raise LdapError("Invalid username or password")
            if len(entries) > 1:
                log.warning("LDAP authentication failed for %r: ambiguous (%d entries)", clean_user, len(entries))
                raise LdapError("Invalid username or password")

            entry = entries[0]
            user_dn = str(entry.entry_dn or "").strip()
            if not user_dn:
                log.warning("LDAP authentication failed for %r: bad credentials (empty DN)", clean_user)
                raise LdapError("Invalid username or password")
            groups = _resolve_groups(conn, entry, user_dn, base_dn, cfg)
        finally:
            conn.unbind()
    except LdapError:
        raise
    except LDAPException as exc:
        raise LdapError(f"LDAP search failed: {exc}") from exc

    if before_bind is not None:
        before_bind(user_dn)
    try:
        user_conn = _open_connection(
            ldap3,
            server,
            use_ssl,
            starttls,
            bind_dn=user_dn,
            bind_pw=password,
            allow_insecure=allow_insecure,
        )
        user_conn.unbind()
    except (LdapError, LDAPException) as exc:
        log.warning("LDAP authentication failed for %r: bad credentials (%s)", clean_user, exc)
        raise LdapError("Invalid username or password") from exc

    display_vals = _entry_attr(entry, "displayName") or _entry_attr(entry, "cn")
    mail_vals = _entry_attr(entry, "mail")

    return {
        "issuer": server_identity(cfg),
        "subject": user_dn,
        "dn": user_dn,
        "username": clean_user,
        "display_name": display_vals[0] if display_vals else clean_user,
        "email": mail_vals[0] if mail_vals else "",
        "groups": groups,
    }


_LOCKED_ATTRS = ("userAccountControl", "nsAccountLock", "pwdAccountLockedTime")


def _normalize_dn(dn: str) -> str:
    return ",".join(part.strip() for part in (dn or "").strip().lower().split(","))


def _entry_disabled(entry) -> bool:
    """True when the directory marks the account disabled: AD `userAccountControl` bit 2, 389-DS/FreeIPA
    `nsAccountLock`, or OpenLDAP ppolicy `pwdAccountLockedTime`."""
    uac_vals = _entry_attr(entry, "userAccountControl")
    if uac_vals:
        try:
            if int(uac_vals[0]) & 2:
                return True
        except ValueError:
            pass
    if any(v.strip().lower() == "true" for v in _entry_attr(entry, "nsAccountLock")):
        return True
    return any(v.strip() for v in _entry_attr(entry, "pwdAccountLockedTime"))


def lookup_only(username: str, cfg: dict, bind_pw: str = "", ca_pem: str = "") -> None:
    """The directory work of a sign-in without trying any password: service bind and a search for the name.

    Run when a login stops at a local account while LDAP is on, so that path costs the same directory round trip as
    a name that falls through to the directory (no user bind, the typed password is never sent). Never raises.
    """
    try:
        clean_user = (username or "").strip()
        base_dn = (cfg.get("base_dn") or "").strip()
        if not clean_user or not base_dn:
            return
        ldap3, _exc = _import_ldap3()
        server, use_ssl = _build_server(ldap3, cfg, ca_pem=ca_pem)
        conn = _open_connection(
            ldap3,
            server,
            use_ssl,
            bool(cfg.get("starttls", False)),
            bind_dn=(cfg.get("bind_dn") or "").strip(),
            bind_pw=bind_pw,
            allow_insecure=bool(cfg.get("allow_insecure_ldap", False)),
        )
        try:
            tpl = cfg.get("user_filter") or "(&(objectClass=person)(uid={username}))"
            conn.search(search_base=base_dn, search_filter=tpl.replace("{username}", _escape_filter_chars(clean_user)),
                        attributes=["uid"])
        finally:
            conn.unbind()
    except Exception:  # noqa: BLE001 - timing filler only; its outcome is never used
        return


def sync_user_status(
    username: str,
    cfg: dict,
    bind_pw: str = "",
    ca_pem: str = "",
    *,
    user_dn: str = "",
) -> dict | None:
    """Check if an LDAP user still exists and is enabled, returning updated profile/role or None if removed.

    Only an authoritative answer removes an account: the directory says noSuchObject for `user_dn` (the DN stored
    at sign-in). A search that fails (busy, unavailable, a limit, no access, a referral) raises LdapError, and so does
    a name that finds nothing when no DN is stored; the caller keeps the account as it is. When the name finds no
    entry, or another one (a reused username), the stored DN itself is read: the account follows its entry.
    """
    demo.stop()
    clean_user = (username or "").strip()
    if not clean_user:
        raise LdapError("Username is required")

    ldap3, LDAPException = _import_ldap3()
    server, use_ssl = _build_server(ldap3, cfg, ca_pem=ca_pem)
    starttls = bool(cfg.get("starttls", False))
    allow_insecure = bool(cfg.get("allow_insecure_ldap", False))
    bind_dn = (cfg.get("bind_dn") or "").strip()
    base_dn = (cfg.get("base_dn") or "").strip()
    if not base_dn:
        raise LdapError("LDAP base_dn is not configured")

    user_filter_tpl = cfg.get("user_filter") or "(&(objectClass=person)(uid={username}))"
    search_filter = user_filter_tpl.replace("{username}", _escape_filter_chars(clean_user))
    group_attr = (cfg.get("group_attr") or "memberOf").strip()
    attrs = list(dict.fromkeys([group_attr, "uid", "cn", "displayName", "mail", *_LOCKED_ATTRS]))

    try:
        conn = _open_connection(
            ldap3,
            server,
            use_ssl,
            starttls,
            bind_dn=bind_dn,
            bind_pw=bind_pw,
            allow_insecure=allow_insecure,
        )
        try:
            entries = _search(conn, search_base=base_dn, search_filter=search_filter, attributes=attrs)
            if user_dn:
                mine = [e for e in entries if _normalize_dn(str(e.entry_dn or "")) == _normalize_dn(user_dn)]
                if mine:
                    entry = mine[0]
                else:
                    if entries:
                        log.warning("LDAP sync: %r now names a different entry; reading the stored DN", clean_user)
                    entry = _entry_at_dn(ldap3, conn, user_dn, attrs)
                    if entry is None:
                        return None
            else:
                if not entries:
                    raise LdapError("LDAP sync: no entry found and no stored DN to check")
                if len(entries) > 1:
                    raise LdapError("Ambiguous LDAP user match")
                entry = entries[0]
            found_dn = str(entry.entry_dn or "").strip()
            groups = _resolve_groups(conn, entry, found_dn, base_dn, cfg)
        finally:
            conn.unbind()
    except LdapError:
        raise
    except LDAPException as exc:
        raise LdapError(f"LDAP user sync failed: {exc}") from exc

    active = not _entry_disabled(entry)

    display_vals = _entry_attr(entry, "displayName") or _entry_attr(entry, "cn")
    mail_vals = _entry_attr(entry, "mail")

    return {
        "active": active,
        "display_name": display_vals[0] if display_vals else clean_user,
        "email": mail_vals[0] if mail_vals else "",
        "groups": groups,
        "dn": found_dn,
    }


def test_connection(
    cfg: dict,
    bind_pw: str = "",
    sample_user: str = "",
    ca_pem: str = "",
) -> dict:
    """Verify LDAP connectivity, TLS/StartTLS, service bind, and optional sample user search."""
    demo.stop()
    ldap3, LDAPException = _import_ldap3()
    server, use_ssl = _build_server(ldap3, cfg, ca_pem=ca_pem)
    starttls = bool(cfg.get("starttls", False))
    allow_insecure = bool(cfg.get("allow_insecure_ldap", False))
    bind_dn = (cfg.get("bind_dn") or "").strip()
    base_dn = (cfg.get("base_dn") or "").strip()

    try:
        conn = _open_connection(
            ldap3,
            server,
            use_ssl,
            starttls,
            bind_dn=bind_dn,
            bind_pw=bind_pw,
            allow_insecure=allow_insecure,
        )
        try:
            sample_dn = ""
            if sample_user.strip():
                if not base_dn:
                    raise LdapError("LDAP base_dn is required to search sample_user")
                tpl = cfg.get("user_filter") or "(&(objectClass=person)(uid={username}))"
                flt = tpl.replace("{username}", _escape_filter_chars(sample_user.strip()))
                found = _search(conn, search_base=base_dn, search_filter=flt, attributes=["cn"])
                if found:
                    sample_dn = str(found[0].entry_dn)
            return {
                "ok": True,
                "url": cfg.get("url", ""),
                "bound_dn": bind_dn or "anonymous",
                "sample_dn": sample_dn,
            }
        finally:
            conn.unbind()
    except LdapError:
        raise
    except LDAPException as exc:
        raise LdapError(f"LDAP connection test failed: {exc}") from exc

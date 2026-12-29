"""Live security-state capture and serialization (`live.xml`) for same-host restore."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as SafeET

from .... import events, safe_fs
from ..errors import StoreError, StoreUnavailable
from .models import (
    _LIVE_CARRIED_SETS,
    _LIVE_REPLACED_TABLES,
    _LIVE_UNION_TABLES,
    _LIVE_USER_COLS,
    _atomic_write_bytes,
    _build_conninfo_for_role,
    _connect,
    _parse_dt,
    _psycopg,
    _to_bytes,
    _utc_iso,
)
from .pg_dump_restore import _secret_table_cols


class LiveNotInitialised(StoreError):
    """The live database lacks the tables or the policy that its security state is read from."""


def _file_store_last_id() -> int:
    try:
        return int(events.last_id())
    except Exception:  # noqa: BLE001
        return 0


def _encode_scalar_attr(val: Any) -> tuple[str, str]:
    """Encode a Python/PostgreSQL value into ``(kind, text)`` for XML storage."""
    if val is None:
        return "null", ""
    if isinstance(val, bool):
        return "bool", "true" if val else "false"
    if isinstance(val, int):
        return "int", str(val)
    if isinstance(val, (bytes, bytearray, memoryview)):
        return "hex", _to_bytes(val).hex()
    if isinstance(val, datetime):
        return "dt", _utc_iso(val)
    if isinstance(val, (list, tuple)):
        return "list", ""
    return "str", str(val)


def _decode_scalar_el(el: ET.Element) -> Any:
    kind = el.get("kind", "str")
    text = el.text or ""
    if kind == "null":
        return None
    if kind == "bool":
        return text == "true"
    if kind == "int":
        return int(text)
    if kind == "hex":
        return bytes.fromhex(text)
    if kind == "dt":
        return _parse_dt(text)
    if kind == "list":
        return [(item.text or "") for item in el.findall("item")]
    return text


def _append_field_el(parent: ET.Element, name: str, val: Any) -> None:
    kind, text = _encode_scalar_attr(val)
    f = ET.SubElement(parent, "col", name=name, kind=kind)
    if kind == "list":
        for item in val:
            it = ET.SubElement(f, "item")
            it.text = str(item)
    elif kind != "null":
        f.text = text


def _identity_values(cur: Any) -> list[tuple[str, str, str, int]]:
    """(schema, table, column, last value given out or 0) of each listed identity column the database has."""
    from .steps import _IDENTITY_COLUMNS  # steps imports this module

    out: list[tuple[str, str, str, int]] = []  # one entry per column that exists
    for sch, tbl, col in _IDENTITY_COLUMNS:
        cur.execute("SELECT to_regclass(%s)", (f"{sch}.{tbl}",))
        if cur.fetchone()[0] is None:
            continue
        cur.execute("SELECT coalesce(pg_catalog.pg_sequence_last_value("
                    "pg_catalog.pg_get_serial_sequence(%s, %s)::regclass), 0)", (f"{sch}.{tbl}", col))
        out.append((sch, tbl, col, int(cur.fetchone()[0])))
    return out


def _append_given_ids(root: ET.Element, cur: Any) -> None:
    """Add what the database has given out (identity values, selection generations) to `root`. A read that fails adds
    nothing, and the restore then leaves a gap; the savepoint keeps the capture's transaction usable."""
    try:
        cur.execute("SAVEPOINT given_ids")
        values = _identity_values(cur)
        generations: list[Any] = []
        cur.execute("SELECT to_regclass('ops.inventory_selection') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("SELECT selection_key, generation FROM ops.inventory_selection ORDER BY selection_key")
            generations = list(cur.fetchall())
        given = ET.Element("given-ids")
        for sch, tbl, col, last in values:
            ET.SubElement(given, "identity", schema=sch, table=tbl, column=col, last=str(last))
        for key, generation in generations:
            ET.SubElement(given, "selection", key=str(key), generation=str(int(generation)))
        cur.execute("RELEASE SAVEPOINT given_ids")
    except Exception:  # noqa: BLE001 - "cannot be read" is an answer here
        try:
            cur.execute("ROLLBACK TO SAVEPOINT given_ids")
        except Exception:  # noqa: BLE001
            pass
        return
    root.append(given)


def _append_given_ids_of_damaged(root: ET.Element, live_conninfo: str) -> None:
    """Disaster mode: add whatever ids the database still answers with. Nothing here says they are all of them (a
    rebuilt host, a half-finished restore), so a disaster restore leaves its gap on top of them in every case."""
    try:
        conn = _connect(live_conninfo, autocommit=False)
        try:
            with conn.cursor() as cur:
                _append_given_ids(root, cur)
            conn.rollback()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return


def _write_disaster_live_state(live_xml_path: Path, live_conninfo: str | None = None) -> str:
    """``live.xml`` for disaster mode, which only the caller's explicit request selects (revision 5 §11.5)."""
    root = ET.Element("live-security-state", version="1", mode="disaster", file_last_id=str(_file_store_last_id()))
    if live_conninfo is not None:
        _append_given_ids_of_damaged(root, live_conninfo)
    ET.indent(root)
    _atomic_write_bytes(live_xml_path, ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n", 0o600)
    return "disaster"


def _capture_live_state(live_conninfo: str, live_xml_path: Path) -> str:
    """Read live security state read-only into ``live.xml`` and return ``'same_host'``.

    Security invariant: never falls back to disaster mode; a live database that cannot
    be read, is not initialised, or has no policy raises and writes nothing so the
    restore aborts before step 2.
    """
    psycopg, sql, _ts = _psycopg()
    file_last_id = _file_store_last_id()
    root = ET.Element("live-security-state", version="1", file_last_id=str(file_last_id))

    conn = _connect(live_conninfo, autocommit=False)

    try:
        with conn.cursor() as cur:
            cur.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute(
                "SELECT to_regclass('identity.app_user'), to_regclass('policy.document'), "
                "to_regclass('policy.role'), to_regclass('audit.chain_head')"
            )
            regs = cur.fetchone()
            if not regs or any(r is None for r in regs):
                raise LiveNotInitialised(
                    "the live Enterprise database is not initialised, so its security state cannot be read; "
                    "nothing was changed (restore with --disaster to skip the never-wider rules)"
                )

            cur.execute(
                "SELECT version, created_at, written_by, actor_type, actor_id, actor_name, reason, "
                "document, document_sha256, toggles_on, admins_local_only, password_max_age_days, "
                "browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
                "sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
                "manager_min_aal, admin_min_aal, audit_keep_days, auditor_min_aal, "
                "sso_mfa_contexts, step_up_directory_exempt, step_up_service_accounts_exempt, "
                "service_accounts_delegated_max_days "
                "FROM policy.document ORDER BY version DESC LIMIT 1"
            )
            pol_row = cur.fetchone()
            if pol_row is None:
                raise LiveNotInitialised(
                    "the live Enterprise database has no policy, so its security state cannot be read; "
                    "nothing was changed (restore with --disaster to skip the never-wider rules)"
                )

            root.set("mode", "same_host")
            _append_given_ids(root, cur)
            cur.execute("SELECT to_regclass('production.scope_deployment')")
            scope_revision = 0
            if cur.fetchone()[0] is not None:
                cur.execute("SELECT revision FROM production.scope_deployment WHERE singleton")
                policy = cur.fetchone()
                scope_revision = policy[0] if policy else 0
            root.set("production_scope_revision", str(scope_revision))
            cur.execute("SELECT to_regclass('production.inventory_authority')")
            if cur.fetchone()[0] is not None:
                cur.execute("SELECT authority_id,backend,generation,snapshot_digest FROM production.inventory_authority WHERE singleton")
                authority = cur.fetchone()
                if authority:
                    ET.SubElement(root,"production-inventory",authority=authority[0],backend=authority[1],
                                  generation=str(authority[2]),digest=authority[3])
            cur.execute("SELECT to_regclass('production.printer_profile')")
            if cur.fetchone()[0] is not None:
                cur.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='production.printer_profile'::regclass "
                    "AND attname='configuration_floor' AND NOT attisdropped)"
                )
                if cur.fetchone()[0]:
                    cur.execute("SELECT printer_id, configuration_floor FROM production.printer_profile ORDER BY printer_id")
                    floors_el = ET.SubElement(root, "production-printer-floors")
                    for printer_id, floor in cur.fetchall():
                        ET.SubElement(floors_el, "printer", id=str(printer_id), floor=str(int(floor)))



            # 1. Policy document + derived rows
            pol_cols = (
                "version", "created_at", "written_by", "actor_type", "actor_id", "actor_name", "reason",
                "document", "document_sha256", "toggles_on", "admins_local_only", "password_max_age_days",
                "browser_idle_s", "browser_abs_s", "client_sliding_s", "client_abs_s",
                "sso_client_sliding_s", "sso_client_abs_s", "max_sessions_per_user",
                "manager_min_aal", "admin_min_aal", "audit_keep_days", "auditor_min_aal",
                "sso_mfa_contexts", "step_up_directory_exempt", "step_up_service_accounts_exempt",
                "service_accounts_delegated_max_days",
            )
            pol_ver = int(pol_row[0])
            pol_el = ET.SubElement(root, "policy")
            doc_el = ET.SubElement(pol_el, "document")
            for name, val in zip(pol_cols, pol_row):
                _append_field_el(doc_el, name, val)

            cur.execute(
                "SELECT source, issuer, jit, default_role "
                "FROM policy.source_setting WHERE version = %s ORDER BY source",
                (pol_ver,),
            )
            ss_el = ET.SubElement(pol_el, "source-settings")
            for row in cur.fetchall():
                item = ET.SubElement(ss_el, "row")
                for name, val in zip(("source", "issuer", "jit", "default_role"), row):
                    _append_field_el(item, name, val)

            cur.execute(
                "SELECT source, kind, ord, group_exact, role_id "
                "FROM policy.group_rule WHERE version = %s ORDER BY source, kind, ord",
                (pol_ver,),
            )
            gr_el = ET.SubElement(pol_el, "group-rules")
            for row in cur.fetchall():
                item = ET.SubElement(gr_el, "row")
                for name, val in zip(("source", "kind", "ord", "group_exact", "role_id"), row):
                    _append_field_el(item, name, val)

            cur.execute(
                "SELECT kind, role_id FROM policy.device_role WHERE version = %s ORDER BY kind",
                (pol_ver,),
            )
            dr_el = ET.SubElement(pol_el, "device-roles")
            for row in cur.fetchall():
                item = ET.SubElement(dr_el, "row")
                for name, val in zip(("kind", "role_id"), row):
                    _append_field_el(item, name, val)

            # 2. Roles & grants
            cur.execute(
                "SELECT id, name, builtin, device, admin_class, created_at, updated_at, written_by "
                "FROM policy.role ORDER BY id"
            )
            roles_el = ET.SubElement(root, "roles")
            role_cols = ("id", "name", "builtin", "device", "admin_class", "created_at", "updated_at", "written_by")
            for row in cur.fetchall():
                item = ET.SubElement(roles_el, "role")
                for name, val in zip(role_cols, row):
                    _append_field_el(item, name, val)

            cur.execute(
                "SELECT role_id, scope, name, level FROM policy.role_grant ORDER BY role_id, scope, name"
            )
            grants_el = ET.SubElement(root, "role-grants")
            for row in cur.fetchall():
                item = ET.SubElement(grants_el, "grant")
                for name, val in zip(("role_id", "scope", "name", "level"), row):
                    _append_field_el(item, name, val)

            # 3. Accounts
            cur.execute(
                sql.SQL("SELECT {} FROM identity.app_user ORDER BY id").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in _LIVE_USER_COLS)
                )
            )
            users_el = ET.SubElement(root, "users")
            for row in cur.fetchall():
                item = ET.SubElement(users_el, "user")
                for name, val in zip(_LIVE_USER_COLS, row):
                    _append_field_el(item, name, val)

            # 4. Credentials & per-type secret tables (generic over identity.credential_type)
            cur.execute(
                "SELECT id, user_id, type, state, name, created_at, changed_at, last_used_at, expires_at, written_by "
                "FROM identity.credential ORDER BY user_id, id"
            )
            creds_el = ET.SubElement(root, "credentials")
            cred_cols = (
                "id", "user_id", "type", "state", "name",
                "created_at", "changed_at", "last_used_at", "expires_at", "written_by",
            )
            for row in cur.fetchall():
                item = ET.SubElement(creds_el, "credential")
                for name, val in zip(cred_cols, row):
                    _append_field_el(item, name, val)

            cur.execute("SELECT id, secret_table FROM identity.credential_type ORDER BY id")
            secret_tables_el = ET.SubElement(root, "credential-secrets")
            for ctype, secret_table in cur.fetchall():
                if "." not in str(secret_table):
                    continue
                st_sch, st_tbl = str(secret_table).split(".", 1)
                cols = _secret_table_cols(cur, st_sch, st_tbl)
                if not cols:
                    continue
                tbl_el = ET.SubElement(secret_tables_el, "secret-table", type=str(ctype), table=f"{st_sch}.{st_tbl}")
                cur.execute(
                    sql.SQL("SELECT {cols} FROM {sch}.{tbl}").format(
                        cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                        sch=sql.Identifier(st_sch),
                        tbl=sql.Identifier(st_tbl),
                    )
                )
                for row in cur.fetchall():
                    r_el = ET.SubElement(tbl_el, "row")
                    for cname, cval in zip(cols, row):
                        _append_field_el(r_el, cname, cval)

            # 5. Service accounts, CIDRs, disables
            cur.execute(
                "SELECT id, name, token_hash, role_id, owner_id, created_by, created_at, "
                "expires_at, active, last_used_at "
                "FROM identity.service_account ORDER BY id"
            )
            sas_el = ET.SubElement(root, "service-accounts")
            sa_cols = (
                "id", "name", "token_hash", "role_id", "owner_id",
                "created_by", "created_at", "expires_at", "active", "last_used_at",
            )
            for row in cur.fetchall():
                item = ET.SubElement(sas_el, "sa")
                for name, val in zip(sa_cols, row):
                    _append_field_el(item, name, val)

            cur.execute(
                "SELECT service_account_id, cidr::text FROM identity.service_account_cidr ORDER BY service_account_id, cidr"
            )
            cidrs_el = ET.SubElement(root, "service-account-cidrs")
            for sa_id, cidr in cur.fetchall():
                item = ET.SubElement(cidrs_el, "cidr")
                _append_field_el(item, "service_account_id", sa_id)
                _append_field_el(item, "cidr", cidr)

            cur.execute(
                "SELECT service_account_id, reason, at, written_by "
                "FROM identity.service_account_disable ORDER BY service_account_id"
            )
            dis_el = ET.SubElement(root, "service-account-disables")
            for row in cur.fetchall():
                item = ET.SubElement(dis_el, "disable")
                for name, val in zip(("service_account_id", "reason", "at", "written_by"), row):
                    _append_field_el(item, name, val)

            # 6. SCIM token
            cur.execute("SELECT token_hash, created_at FROM federation.scim_token WHERE singleton")
            scim_row = cur.fetchone()
            if scim_row is not None:
                scim_el = ET.SubElement(root, "scim-token")
                _append_field_el(scim_el, "token_hash", scim_row[0])
                _append_field_el(scim_el, "created_at", scim_row[1])

            # 7. Chain head
            cur.execute(
                "SELECT last_id, chain_id, chain_hash, pruned_below, pruned_anchor_hash "
                "FROM audit.chain_head WHERE singleton"
            )
            ch_row = cur.fetchone()
            if ch_row is not None:
                ch_el = ET.SubElement(root, "chain-head")
                for name, val in zip(("last_id", "chain_id", "chain_hash", "pruned_below", "pruned_anchor_hash"), ch_row):
                    _append_field_el(ch_el, name, val)

            # 8. Session revocations, configuration secrets and replay caches (carried in step 4)
            for el_name, query, cols in _LIVE_CARRIED_SETS:
                cur.execute(query)
                set_el = ET.SubElement(root, el_name)
                for row in cur.fetchall():
                    item = ET.SubElement(set_el, "row")
                    for name, val in zip(cols, row):
                        _append_field_el(item, name, val)

            # 9. ACME account keys, conditions, forwarding cursors, chain starts and drained spool ids, every column
            for el_name, sch, tbl in _LIVE_REPLACED_TABLES + _LIVE_UNION_TABLES:
                tcols = _secret_table_cols(cur, sch, tbl)
                set_el = ET.SubElement(root, el_name)
                cur.execute(
                    sql.SQL("SELECT {cols} FROM {sch}.{tbl}").format(
                        cols=sql.SQL(", ").join(sql.Identifier(c) for c in tcols),
                        sch=sql.Identifier(sch),
                        tbl=sql.Identifier(tbl),
                    )
                )
                for row in cur.fetchall():
                    item = ET.SubElement(set_el, "row")
                    for name, val in zip(tcols, row):
                        _append_field_el(item, name, val)

            # 10. Production gateway bindings, protocol profiles, and automation grants (guarded for pre-0027/0029)
            cur.execute("SELECT to_regclass('production.gateway_client_binding') IS NOT NULL")
            if cur.fetchone()[0]:
                gcb_cols = (
                    "service_account_id", "owner_id", "client_kind", "allowed_endpoints",
                    "allowed_projects", "allowed_profiles", "allowed_operations",
                    "require_mtls", "max_requests_per_min", "enabled", "revoked_at",
                )
                cur.execute(
                    "SELECT service_account_id, owner_id, client_kind, allowed_endpoints, "
                    "allowed_projects, allowed_profiles, allowed_operations, "
                    "require_mtls, max_requests_per_min, enabled, revoked_at "
                    "FROM production.gateway_client_binding ORDER BY service_account_id"
                )
                gcb_el = ET.SubElement(root, "gateway-client-bindings")
                for row in cur.fetchall():
                    item = ET.SubElement(gcb_el, "row")
                    for name, val in zip(gcb_cols, row):
                        _append_field_el(item, name, val)

            cur.execute("SELECT to_regclass('production.gateway_protocol_profile') IS NOT NULL")
            if cur.fetchone()[0]:
                gpp_cols = ("profile_id", "profile_revision", "status", "invalidated_reason", "invalidated_at")
                cur.execute(
                    "SELECT profile_id, profile_revision, status, invalidated_reason, invalidated_at "
                    "FROM production.gateway_protocol_profile ORDER BY profile_id, profile_revision"
                )
                gpp_el = ET.SubElement(root, "gateway-protocol-profiles")
                for row in cur.fetchall():
                    item = ET.SubElement(gpp_el, "row")
                    for name, val in zip(gpp_cols, row):
                        _append_field_el(item, name, val)

            cur.execute("SELECT to_regclass('production.automation_grant') IS NOT NULL")
            if cur.fetchone()[0]:
                ag_cols = (
                    "grant_id", "scope_kind", "scope_id", "allowed_actions",
                    "revoked_at", "revoked_by", "revoke_reason",
                )
                cur.execute(
                    "SELECT grant_id, scope_kind, scope_id, allowed_actions, "
                    "revoked_at, revoked_by, revoke_reason "
                    "FROM production.automation_grant ORDER BY grant_id"
                )
                ag_el = ET.SubElement(root, "automation-grants")
                for row in cur.fetchall():
                    item = ET.SubElement(ag_el, "row")
                    for name, val in zip(ag_cols, row):
                        _append_field_el(item, name, val)

            conn.rollback()
    except psycopg.Error as exc:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise StoreUnavailable(
            f"the live Enterprise security state could not be read ({exc}); nothing was changed"
        ) from exc
    except BaseException:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()

    ET.indent(root)
    _atomic_write_bytes(live_xml_path, ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n", 0o600)
    return "same_host"


def _raise_saved_ids(cur: Any, live_xml_path: Path) -> None:
    """Read the ids again in the transaction that is about to drop the schemas, after locking what is read, and keep
    the higher values in `live.xml`: what was given out since the first read does not come back. A file that carries
    no ids is left as it is (the restore then leaves a gap)."""
    from .steps import _IDENTITY_COLUMNS  # steps imports this module

    raw = safe_fs.read_bytes(live_xml_path) if safe_fs.supported() else live_xml_path.read_bytes()
    root = SafeET.fromstring(raw)
    given = root.find("given-ids")
    if given is None:
        return
    _psycopg_mod, sql, _ts = _psycopg()
    for sch, tbl in [(s, t) for s, t, _c in _IDENTITY_COLUMNS] + [("ops", "inventory_selection")]:
        cur.execute("SELECT to_regclass(%s)", (f"{sch}.{tbl}",))
        if cur.fetchone()[0] is not None:
            cur.execute(sql.SQL("LOCK TABLE {}.{} IN ACCESS EXCLUSIVE MODE").format(*map(sql.Identifier, (sch, tbl))))
    fresh = ET.Element("live")  # holds the second reading
    _append_given_ids(fresh, cur)
    now = fresh.find("given-ids")
    if now is None:
        raise StoreError("the live database's ids cannot be read again, so nothing was changed")
    for tag, names, value in (("identity", ("schema", "table", "column"), "last"), ("selection", ("key",), "generation")):
        saved = {tuple(el.get(n) for n in names): el for el in given.findall(tag)}  # the first reading, by name
        for el in now.findall(tag):
            old = saved.get(tuple(el.get(n) for n in names))
            if old is None:
                given.append(el)
            elif int(el.get(value) or "0") > int(old.get(value) or "0"):
                old.set(value, el.get(value) or "0")
    _atomic_write_bytes(live_xml_path, ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n", 0o600)


def _row_dict(el: ET.Element) -> dict[str, Any]:
    return {c.get("name") or "": _decode_scalar_el(c) for c in el.findall("col")}


def _read_live_state(live_xml_path: Path) -> dict[str, Any]:
    raw = safe_fs.read_bytes(live_xml_path) if safe_fs.supported() else live_xml_path.read_bytes()
    root = SafeET.fromstring(raw)
    mode = root.get("mode", "disaster")
    out: dict[str, Any] = {
        "mode": mode,
        "production_scope_revision": int(root.get("production_scope_revision", "-1")),
        "file_last_id": int(root.get("file_last_id") or "0"),
        "chain_head": None,
    }
    inventory = root.find("production-inventory")
    out["production_inventory"] = inventory.attrib if inventory is not None else None
    out["production_printer_floors"] = {
        el.get("id") or "": int(el.get("floor") or "1")
        for el in root.findall("production-printer-floors/printer")
        if el.get("id")
    }
    given = root.find("given-ids")
    out["identity_values"] = None if given is None else {
        (el.get("schema") or "", el.get("table") or "", el.get("column") or ""): int(el.get("last") or "0")
        for el in given.findall("identity")
    }
    out["selection_generations"] = None if given is None else {
        el.get("key") or "": int(el.get("generation") or "0") for el in given.findall("selection")
    }
    if mode != "same_host":
        return out
    pol_el = root.find("policy")
    out["policy"] = {
        "document": _row_dict(pol_el.find("document")) if pol_el is not None and pol_el.find("document") is not None else None,
        "source_settings": [_row_dict(r) for r in (pol_el.findall("source-settings/row") if pol_el is not None else [])],
        "group_rules": [_row_dict(r) for r in (pol_el.findall("group-rules/row") if pol_el is not None else [])],
        "device_roles": [_row_dict(r) for r in (pol_el.findall("device-roles/row") if pol_el is not None else [])],
    }
    out["roles"] = [_row_dict(r) for r in root.findall("roles/role")]
    out["role_grants"] = [_row_dict(r) for r in root.findall("role-grants/grant")]
    out["users"] = [_row_dict(r) for r in root.findall("users/user")]
    out["credentials"] = [_row_dict(r) for r in root.findall("credentials/credential")]
    secrets_by_table: list[tuple[str, str, list[dict[str, Any]]]] = []
    for st in root.findall("credential-secrets/secret-table"):
        secrets_by_table.append((
            st.get("type") or "",
            st.get("table") or "",
            [_row_dict(r) for r in st.findall("row")],
        ))
    out["credential_secrets"] = secrets_by_table
    out["service_accounts"] = [_row_dict(r) for r in root.findall("service-accounts/sa")]
    out["service_account_cidrs"] = [_row_dict(r) for r in root.findall("service-account-cidrs/cidr")]
    out["service_account_disables"] = [_row_dict(r) for r in root.findall("service-account-disables/disable")]
    scim_el = root.find("scim-token")
    out["scim_token"] = _row_dict(scim_el) if scim_el is not None else None
    ch_el = root.find("chain-head")
    out["chain_head"] = _row_dict(ch_el) if ch_el is not None else None
    for el_name, _query, _cols in _LIVE_CARRIED_SETS:
        out[el_name] = [_row_dict(r) for r in root.findall(f"{el_name}/row")]
    for el_name, _sch, _tbl in _LIVE_REPLACED_TABLES + _LIVE_UNION_TABLES:
        if root.find(el_name) is not None:
            out[el_name] = [_row_dict(r) for r in root.findall(f"{el_name}/row")]
    for xml_name, dict_key in (
        ("gateway-client-bindings", "gateway_client_bindings"),
        ("gateway-protocol-profiles", "gateway_protocol_profiles"),
        ("automation-grants", "automation_grants"),
    ):
        el = root.find(xml_name)
        if el is not None:
            out[dict_key] = [_row_dict(r) for r in el.findall("row")]
    return out


def resume_live_state(state: dict[str, Any], target_conninfo: str | None = None) -> Path | None:
    """The live state a ``--resume`` of the restore in ``state`` (``pending_marker``) applies: its saved ``live.xml``
    once the database has been changed, None while the database is untouched (resume reads it again then)."""
    from .steps import _restore_pending_row_state

    if target_conninfo is None:
        target_conninfo, _params, _role = _build_conninfo_for_role("owner")
    row = _restore_pending_row_state(target_conninfo)
    if row is None:
        raise StoreUnavailable("the Enterprise database cannot be read, so the restore state is unknown")
    live_xml = Path(state["work_dir"]) / "live.xml"
    if row or state["step"] == "loaded":
        if not live_xml.is_file():
            raise StoreError(f"the unfinished restore's live state ({live_xml}) is missing")
        return live_xml
    return None

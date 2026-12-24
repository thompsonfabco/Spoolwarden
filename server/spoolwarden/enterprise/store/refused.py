"""A refused rights check in words: the role and the right, and what helps. Every surface says it the same way."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .conninfo import LOGIN_ROLE_KEYS
from .errors import RoleCheckError

FLAG_NAMES = ("SUPERUSER", "CREATEROLE", "CREATEDB", "REPLICATION", "BYPASSRLS")  # pg_roles flags no login role has

_FIXES = {    # RoleCheckError.check -> the catalogue text of what to do; any other check has the general one
    "role_privileges": "cli_ent_db_fix_privileges",
    "role_membership": "cli_ent_db_fix_membership",
    "owns_nothing": "cli_ent_db_fix_owns",
    "current_user": "cli_ent_db_fix_login",
    "process_role": "cli_ent_db_fix_role_names",
    "role_missing": "cli_ent_db_fix_role_names",
    "login_off": "cli_ent_db_fix_login_off",
    "connect_off": "cli_ent_db_fix_connect",
}

_LOGIN_OFF = re.compile(r'role "([^"]+)" is not permitted to log in')    # the server's words at such a login


def fix_of(check: str) -> str:
    """What helps against the refused `check`."""
    from ...locations_cli import text as say

    return say(_FIXES.get(check, "cli_ent_db_fix_other"), command="spoolwarden")


def what_of(why: str) -> str:
    """That the database answers and what it was refused for."""
    from ...locations_cli import text as say

    return say("ent_db_rights_refused", why=why)


def sign_in_words() -> str:
    """All a person at a sign-in page reads of a refused check: no role names."""
    from ...station.page import catalogue_text

    return catalogue_text(
        "ent_db_rights_banner",
        "Sign-in and changes are paused: the administrator must look at the database's rights.")


def login_off(words: str) -> RoleCheckError | None:
    """The refusal in the server's `words` of a role that may not log in, None when they say something else."""
    found = _LOGIN_OFF.search(words)
    if found is None:
        return None
    return RoleCheckError(f"role {found.group(1)} is not permitted to log in", check="login_off")


def _connect_refused(role: str, database: str) -> RoleCheckError:
    return RoleCheckError(f"role {role} may not connect to database {database}", check="connect_off")


def connect_off(words: str, role: str, database: str) -> RoleCheckError | None:
    """The refusal in the server's `words` of `role` without CONNECT on `database`, None when they say something else."""
    return _connect_refused(role, database) if "CONNECT privilege" in words else None


def flags_refused(user: str, flags: Sequence[Any]) -> RoleCheckError | None:
    """`flags` are the role's pg_roles flags, in the order of FLAG_NAMES."""
    bad = [name for name, held in zip(FLAG_NAMES, flags) if held]
    if not bad:
        return None
    return RoleCheckError(f"role {user} has forbidden privilege(s): {', '.join(bad)}", check="role_privileges")


def membership_refused(role_key: str, user: str, members: Sequence[str],
                       roles: Mapping[str, str]) -> RoleCheckError | None:
    """`members` are the roles `user` is a member of; the owner holds the definer roles, but no other login."""
    if role_key == "owner":
        forbidden = {roles[k] for k in LOGIN_ROLE_KEYS if k in roles and k != "owner"}
    else:
        forbidden = {name for name in roles.values() if name != user}
    allowed = {"pg_use_reserved_connections"} if role_key in ("helper_w", "owner") else set()
    if role_key == "owner":
        allowed.add("pg_database_owner")    # the database's owner is a member of it without any grant
    for member in members:
        if member in forbidden:
            return RoleCheckError(f"role {user} is a member of configured role {member}", check="role_membership")
        if member.startswith("pg_") and member not in allowed:
            return RoleCheckError(f"role {user} is a member of disallowed predefined role {member}",
                                  check="role_membership")
    return None


def login_role_refused(cur: Any, roles: Mapping[str, str]) -> RoleCheckError | None:
    """The first configured login role the server's catalogue shows to be refused: it may not log in or connect, has a
    right or a membership it must not have, or is not the owner and owns objects. Any login can read this, so one login answers for all of them; a role the server does
    not have is passed over."""
    for key in LOGIN_ROLE_KEYS:
        if key not in roles:
            continue
        cur.execute(
            "SELECT rolcanlogin, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls "
            "  FROM pg_catalog.pg_roles WHERE rolname = %s", (roles[key],))
        row = cur.fetchone()
        if row is None:
            continue
        if not row[0]:
            return RoleCheckError(f"role {roles[key]} is not permitted to log in", check="login_off")
        refused = flags_refused(roles[key], row[1:])
        if refused is None:
            cur.execute(
                "SELECT r.rolname::text FROM pg_catalog.pg_roles r "
                " WHERE r.rolname <> %s AND pg_catalog.pg_has_role(%s, r.oid, 'MEMBER') ORDER BY 1",
                (roles[key], roles[key]))
            refused = membership_refused(key, roles[key], [str(r[0]) for r in cur.fetchall()], roles)
        if refused is None and key != "owner":
            cur.execute(
                "SELECT 1 FROM pg_catalog.pg_roles r WHERE r.rolname = %s AND ("
                "EXISTS (SELECT 1 FROM pg_catalog.pg_class c WHERE c.relowner = r.oid) OR "
                "EXISTS (SELECT 1 FROM pg_catalog.pg_proc p WHERE p.proowner = r.oid))", (roles[key],))
            if cur.fetchall():
                refused = RoleCheckError(f"runtime role {roles[key]} owns database objects", check="owns_nothing")
        if refused is None:
            cur.execute("SELECT current_database()::text "
                        " WHERE NOT pg_catalog.has_database_privilege(%s, current_database(), 'CONNECT')",
                        (roles[key],))
            for row in cur.fetchall():
                refused = _connect_refused(roles[key], str(row[0]))
        if refused is not None:
            return refused
    return None

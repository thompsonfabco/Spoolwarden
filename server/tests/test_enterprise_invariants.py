"""Permanent architectural invariant and SQL/migration lint proofs (Invariants 2, 3, 5, 13 & rev 5 §14.3).

AST and static scans enforce:
- Invariant 2: `enterprise/auth/signin.py` is the sole Python caller of `sessions._mint_session`; no public
  `sessions.create_session`; no SQL session mint outside `enterprise/store/`.
- Invariant 3: zero provider IDs branched on inside `enterprise/auth/` core modules; zero copies of
  `local_mfa_required` in Python; zero kit-side `_map_role` in federation modules.
- Invariant 13 & rev 5 §14.3 Lint: `psycopg` / `psycopg_pool` and SQL execution exist ONLY under
  `enterprise/store/`; every `.execute()` uses a literal or `psycopg.sql.Composed` (never f-strings, `%`,
  `.format`, or `+`); `store/drill.py` has zero SQL of its own; migrations contain no non-transactional DDL,
  no dynamic SQL (`EXECUTE`/`format(`), no `RAISE` with interpolated values, and obey expand/contract rules.
- Invariant 13 runtime: when Enterprise is ON, zero retired Enterprise XML state files are written.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import enterprise_seal
import pytest

from spoolwarden import config, event_sink, pairing, helper as setup_helper
from spoolwarden.helper import _auth_factors, ops_enterprise_policy
from spoolwarden.enterprise import policy, rbac, service_accounts, sessions, users
from spoolwarden.enterprise.auth import helper_client

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "server" / "spoolwarden"
STORE_DIR = PKG / "enterprise" / "store"
MIGRATIONS_DIR = STORE_DIR / "migrations"
AUTH_CORE_FILES = (
    "enterprise/auth/__init__.py",
    "enterprise/auth/helper_client.py",
    "enterprise/auth/password_hash.py",
    "enterprise/auth/pending.py",
    "enterprise/auth/policy_eval.py",
    "enterprise/auth/registry.py",
    "enterprise/auth/restrictions.py",
    *tuple(p.relative_to(PKG).as_posix() for p in sorted((PKG / "enterprise" / "auth" / "signin").rglob("*.py"))),
    "enterprise/auth/types.py",
)
# Invariant 9: adding a provider changes none of these. The root helper takes its providers from the registry,
# so it is a core file too.
INVARIANT_9_CORE_FILES = AUTH_CORE_FILES + tuple(
    f"helper/{p.name}" for p in sorted((PKG / "helper").glob("*.py"))
)
BUILTIN_PROVIDER_IDS = frozenset({"password", "totp", "recovery", "ldap", "saml", "oidc", "webauthn"})
RETIRED_XML_NAMES = (
    "enterprise.xml",
    "roles.xml",
    "users.xml",
    "secrets.xml",
    "service_accounts.xml",
    "session_seals.xml",
    "sessions.xml",
    "session_revocations.xml",
    "lockouts.xml",
    "mfa_state.xml",
    "mfa_enrol_codes.xml",
    "ext_users.xml",
    "federated_ids.xml",
    "sa_usage.xml",
    "sa_disabled.xml",
    "oidc_states.xml",
    "oidc_logout_jti.xml",
    "saml_requests.xml",
    "forwarded_loopback.xml",
    "siem-cursor.xml",
    "chain-start.xml",
)


def _iter_product_py() -> list[tuple[str, Path]]:
    out = []
    for p in sorted(PKG.rglob("*.py")):
        if "_vendor" in p.parts:
            continue
        out.append((p.relative_to(PKG).as_posix(), p))
    return out


# ---------------------------------------------------------------------------
# 1. Invariant 2: Sole Python session mint (`signin.py` -> `sessions._mint_session`)
# ---------------------------------------------------------------------------


def test_invariant_2_sole_python_session_mint():
    mint_callers: list[str] = []
    public_create_defs: list[str] = []

    for rel, path in _iter_product_py():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and rel == "enterprise/sessions.py":
                if node.name == "create_session":
                    public_create_defs.append(f"{rel}:{node.lineno}")
            if isinstance(node, ast.Call):
                callee = None
                if isinstance(node.func, ast.Name):
                    callee = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    callee = node.func.attr
                if callee == "_mint_session":
                    mint_callers.append(f"{rel}:{node.lineno}")

    assert public_create_defs == [], f"public sessions.create_session must be deleted: {public_create_defs}"
    assert mint_callers, "expected enterprise/auth/signin/ to call _mint_session"
    outside = [c for c in mint_callers if not c.startswith("enterprise/auth/signin/")]
    assert outside == [], f"_mint_session called outside enterprise/auth/signin/: {outside}"


# ---------------------------------------------------------------------------
# 2. Invariant 3 & 5: Zero provider IDs in auth core; no duplicate policy/role-map logic
# ---------------------------------------------------------------------------


def _collect_executable_string_comparisons(tree: ast.AST) -> list[tuple[int, str]]:
    """Return `(lineno, literal)` for string literals compared or passed to `registry.get(...)` in executable code."""
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for part in [node.left, *node.comparators]:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    hits.append((node.lineno, part.value))
                elif isinstance(part, (ast.Tuple, ast.List, ast.Set)):
                    for elt in part.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            hits.append((node.lineno, elt.value))
        elif isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "registry"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                hits.append((node.lineno, node.args[0].value))
    return hits


def test_invariant_3_zero_provider_ids_in_auth_core():
    violations: list[str] = []
    for rel in AUTH_CORE_FILES:
        path = PKG / rel
        assert path.exists(), f"missing auth core file: {rel}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        # In signin/ / policy_eval.py / registry.py / pending.py / restrictions.py, no branching on provider IDs
        if rel.startswith("enterprise/auth/signin/") or rel in (
            "enterprise/auth/policy_eval.py",
            "enterprise/auth/registry.py",
            "enterprise/auth/pending.py",
            "enterprise/auth/restrictions.py",
        ):
            for lineno, literal in _collect_executable_string_comparisons(tree):
                if literal in BUILTIN_PROVIDER_IDS:
                    violations.append(f"{rel}:{lineno} compares against provider ID {literal!r}")
    assert violations == [], "provider IDs found in auth core:\n" + "\n".join(violations)


def test_invariant_9_core_files_hold_no_closed_provider_list():
    """No core file (setup_helper.py included) keeps its own module-level list, set or map of provider ids: the
    registry is the only one, so a new provider needs no core edit."""
    violations: list[str] = []
    for rel in INVARIANT_9_CORE_FILES:
        path = PKG / rel
        assert path.is_file(), f"missing core file: {rel}"
        text = path.read_text(encoding="utf-8")
        for dummy in ("dummy_first", "dummy_second"):
            if dummy in text:
                violations.append(f"{rel} mentions the test-only provider {dummy!r}")
        tree = ast.parse(text, filename=rel)
        for node in tree.body:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
                continue
            value = node.value
            if isinstance(value, ast.Call) and value.args:
                value = value.args[0]                       # frozenset({...}) / tuple([...])
            if isinstance(value, ast.Dict):
                elts = [k for k in value.keys if k is not None]
            elif isinstance(value, (ast.Set, ast.Tuple, ast.List)):
                elts = list(value.elts)
            else:
                continue
            consts = [e.value for e in elts if isinstance(e, ast.Constant)]
            ids = {c for c in consts if c in BUILTIN_PROVIDER_IDS}
            # a list of provider ids only (a list of policy sections that happens to name ldap/saml/oidc is not one)
            if len(ids) >= 2 and len(consts) == len(elts) and all(c in BUILTIN_PROVIDER_IDS for c in consts):
                violations.append(f"{rel}:{node.lineno} keeps a closed provider list {sorted(ids)}")
    assert violations == [], "invariant 9:\n" + "\n".join(violations)


def test_invariant_9_helper_accepts_registered_helper_providers_only(monkeypatch):
    """The helper resolves a provider through the registry: any provider with verifier == "helper" is accepted and
    its kind comes from the provider; a kit-verified or unknown id is refused."""
    from spoolwarden.enterprise.auth import registry
    from spoolwarden.enterprise.auth.types import Kind

    class _Prov:
        def __init__(self, pid, verifier, kind):
            self.id, self.verifier, self.kind = pid, verifier, kind

    added = {"inv9_helper": _Prov("inv9_helper", "helper", Kind.INHERENCE),
             "inv9_kit": _Prov("inv9_kit", "kit", Kind.POSSESSION)}
    real_get = registry.get

    def _get(pid):
        return added[pid] if pid in added else real_get(pid)

    monkeypatch.setattr(registry, "get", _get)
    assert _auth_factors._helper_provider("inv9_helper") is added["inv9_helper"]
    assert _auth_factors._provider_kind("inv9_helper") == "inherence"
    assert _auth_factors._provider_kind("password") == "knowledge"
    for refused in ("inv9_kit", "no_such_provider"):
        with pytest.raises(setup_helper.Refused) as exc:
            _auth_factors._helper_provider(refused)
        assert exc.value.extra.get("code") == "provider_unknown"
        assert _auth_factors._provider_kind(refused) == ""
    assert _auth_factors._compute_aal_from_satisfied(("password", "inv9_helper")) == 2
    assert _auth_factors._compute_aal_from_satisfied(("password", "inv9_kit")) == 1


# The root helper's sign-in and step-up decision code: every factor, the built-in ones included, is its provider's.
HELPER_FACTOR_DECISION_FUNCS = (
    "_helper_provider",
    "_provider_kind",
    "_registered_factor_verify",
    "_helper_factor_dummy",
    "_helper_signin_user",
    "_enterprise_factor_begin",
    "_enterprise_factor_verify",
    "_registered_factor_step_up",
    "_enterprise_factor_step_up",
)


def test_invariant_9_helper_factor_decisions_name_no_provider_and_trust_no_service_account():
    """setup_helper.py decides a factor's begin, verify and step-up without naming a provider id (the password, TOTP
    and recovery checks live in their providers), and resolves the account itself: none of these functions takes the
    account from the service's `user_id` through the request resolver."""
    funcs: dict[str, tuple[str, ast.FunctionDef]] = {}
    for p in sorted((PKG / "helper").rglob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=p.name)
        for n in tree.body:
            if isinstance(n, ast.FunctionDef):
                funcs[n.name] = (f"helper/{p.name}", n)
    for entry in ("_enterprise_factor_begin", "_enterprise_factor_verify", "_enterprise_factor_step_up"):
        assert entry in funcs, f"missing helper function {entry}"
    violations: list[str] = []
    for name in (n for n in HELPER_FACTOR_DECISION_FUNCS if n in funcs):
        rel, fn_node = funcs[name]
        for lineno, literal in _collect_executable_string_comparisons(fn_node):
            if literal in BUILTIN_PROVIDER_IDS:
                violations.append(f"{rel}:{lineno} {name} compares against provider ID {literal!r}")
        for node in ast.walk(fn_node):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_pg_resolve_target_user_optional":
                violations.append(f"{rel}:{node.lineno} {name} takes the account from the request")
    assert violations == [], "invariant 9:\n" + "\n".join(violations)



def test_client_proofs_merged_with_the_session_are_sanitized_first():
    """Wherever a surface merges a client proof with the caller's session token, the client part went
    through `_sanitize_proof` (no override keys, no underscore keys, no forged enterprise_session)."""
    sites: list[str] = []
    bad: list[str] = []
    for rel in (
        *(f"api/{p.name}" for p in sorted((PKG / "api").glob("*.py"))),
        *(str(p.relative_to(PKG).as_posix()) for p in sorted((PKG / "setup_console" / "enterprise").rglob("*.py"))),
    ):
        tree = ast.parse((PKG / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            if not any(isinstance(k, ast.Constant) and k.value == "enterprise_session" for k in node.keys):
                continue
            for key, value in zip(node.keys, node.values):
                if key is not None:
                    continue
                sites.append(f"{rel}:{node.lineno}")
                if not (isinstance(value, ast.Call) and getattr(value.func, "id", "") == "_sanitize_proof"):
                    bad.append(f"{rel}:{node.lineno} merges {ast.unparse(value)} unsanitized")
    assert len(sites) >= 4, sites
    assert bad == [], "\n".join(bad)


def test_invariant_5_no_python_local_mfa_required_or_kit_map_role():
    mfa_copies: list[str] = []
    map_roles: list[str] = []

    for rel, path in _iter_product_py():
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                if node.name == "local_mfa_required":
                    mfa_copies.append(f"{rel}:{node.lineno}")
                if node.name == "_map_role" and rel in (
                    "enterprise/ldap_auth.py",
                    "enterprise/oidc_auth.py",
                    "enterprise/saml_auth.py",
                ):
                    map_roles.append(f"{rel}:{node.lineno}")

    assert mfa_copies == [], f"local_mfa_required must live only in SQL auth.second_factor_required: {mfa_copies}"
    assert map_roles == [], f"kit-side _map_role must be deleted (use policy.role_for_groups): {map_roles}"


# ---------------------------------------------------------------------------
# 3. Invariant 13 & rev 5 §14.3 Lint: psycopg & SQL only in enterprise/store/
# ---------------------------------------------------------------------------


def _is_store_module(rel: str) -> bool:
    return rel.startswith("enterprise/store/")


def test_invariant_13_psycopg_and_sql_only_in_store():
    psycopg_outside: list[str] = []
    sql_exec_outside: list[str] = []
    eager_psycopg: list[str] = []

    for rel, path in _iter_product_py():
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)

        # Check imports of psycopg / psycopg_pool
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in ("psycopg", "psycopg_pool"):
                        if not _is_store_module(rel):
                            psycopg_outside.append(f"{rel}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in ("psycopg", "psycopg_pool"):
                    if not _is_store_module(rel):
                        psycopg_outside.append(f"{rel}:{node.lineno} from {node.module} import ...")

        # Top-level eager import check for enterprise/__init__.py and enterprise/store/__init__.py
        if rel in ("enterprise/__init__.py", "enterprise/store/__init__.py"):
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".")[0] in ("psycopg", "psycopg_pool"):
                            eager_psycopg.append(f"{rel}:{node.lineno}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.split(".")[0] in ("psycopg", "psycopg_pool"):
                        eager_psycopg.append(f"{rel}:{node.lineno}")

        # SQL .execute() / .executemany() outside store/ (excluding sqlite3 calls in base install)
        if not _is_store_module(rel):
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in ("execute", "executemany") and node.args:
                        first = node.args[0]
                        if isinstance(first, ast.Constant) and isinstance(first.value, str):
                            sql_txt = first.value.upper()
                            if any(
                                tok in sql_txt
                                for tok in (
                                    "AUTH.",
                                    "IDENTITY.",
                                    "FEDERATION.",
                                    "POLICY.",
                                    "AUDIT.",
                                    "OPS.",
                                    "CTX.",
                                    "API.",
                                    "V_SELF.",
                                    "V_MANAGER.",
                                    "V_AUDITOR.",
                                    "V_ADMIN.",
                                    "RESTORE_STATE.",
                                )
                            ):
                                sql_exec_outside.append(f"{rel}:{node.lineno}")

    assert psycopg_outside == [], "psycopg imported outside enterprise/store/:\n" + "\n".join(psycopg_outside)
    assert eager_psycopg == [], "eager top-level psycopg import breaks Module-OFF isolation:\n" + "\n".join(eager_psycopg)
    assert sql_exec_outside == [], "Enterprise SQL executed outside enterprise/store/:\n" + "\n".join(sql_exec_outside)


def _is_forbidden_dynamic_sql_expr(expr: ast.AST) -> str | None:
    """Return a reason string if `expr` builds SQL via f-string, %, .format, or string concatenation."""
    if isinstance(expr, ast.JoinedStr):
        return "f-string SQL"
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Mod):
        return "%-formatted SQL"
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        # Allow psycopg.sql.Composed addition only if neither side is a raw string literal
        if (isinstance(expr.left, ast.Constant) and isinstance(expr.left.value, str)) or (
            isinstance(expr.right, ast.Constant) and isinstance(expr.right.value, str)
        ):
            return "string-concatenated SQL"
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "format":
        # Allow psycopg.sql.SQL(...).format(...) ONLY; disallow str.format(...)
        recv = expr.func.value
        if isinstance(recv, ast.Constant) and isinstance(recv.value, str):
            return "str.format() SQL"
        if isinstance(recv, ast.Name) and recv.id not in ("sql",):
            # Could be a str variable calling .format — check if it's sql.SQL(...)
            if not (isinstance(recv, ast.Call)):
                pass
    return None


def test_lint_no_formatted_sql_in_store_and_drill_has_zero_sql():
    bad: list[str] = []
    drill_sql: list[str] = []

    for rel, path in _iter_product_py():
        if not _is_store_module(rel):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)

        # Track assignments in each function/module that build formatted strings
        formatted_vars: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                reason = _is_forbidden_dynamic_sql_expr(node.value)
                if reason:
                    formatted_vars.add(node.targets[0].id)

        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in ("execute", "executemany", "copy") and node.args:
                    if rel == "enterprise/store/drill.py":
                        drill_sql.append(f"{rel}:{node.lineno} .{node.func.attr}()")
                    arg0 = node.args[0]
                    reason = _is_forbidden_dynamic_sql_expr(arg0)
                    if reason:
                        bad.append(f"{rel}:{node.lineno} {reason}")
                    elif isinstance(arg0, ast.Name) and arg0.id in formatted_vars:
                        bad.append(f"{rel}:{node.lineno} executes dynamically formatted variable {arg0.id!r}")

    assert bad == [], "dynamically formatted SQL in enterprise/store/:\n" + "\n".join(bad)
    assert drill_sql == [], f"store/drill.py must have zero SQL of its own (call restore.run): {drill_sql}"


# ---------------------------------------------------------------------------
# 4. Rev 5 §14.3 SQL Migration & PL/pgSQL Function Lint
# ---------------------------------------------------------------------------


_NON_TX_PATTERNS = (
    re.compile(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\b", re.I),
    re.compile(r"\bDROP\s+INDEX\s+CONCURRENTLY\b", re.I),
    re.compile(r"\bREINDEX\s+(?:TABLE|INDEX|SCHEMA|DATABASE)\s+CONCURRENTLY\b", re.I),
    re.compile(r"(?m)^\s*VACUUM\b", re.I),
    re.compile(r"(?m)^\s*ALTER\s+SYSTEM\b", re.I),
)
_EXPAND_FORBIDDEN_PATTERNS = (
    re.compile(r"\bDROP\s+TABLE\b", re.I),
    re.compile(r"\bDROP\s+COLUMN\b", re.I),
    re.compile(r"\bRENAME\s+COLUMN\b", re.I),
    re.compile(r"\bRENAME\s+TO\b", re.I),
    re.compile(r"\bALTER\s+COLUMN\s+\w+\s+(?:SET\s+DATA\s+)?TYPE\b", re.I),
)
_DOLLAR_BODY_RE = re.compile(r"\$\$(.*?)\$\$", re.S)


def _strip_sql_comments(sql_text: str) -> str:
    # Remove -- line comments and /* ... */ block comments for static pattern inspection
    no_block = re.sub(r"/\*.*?\*/", "", sql_text, flags=re.S)
    return re.sub(r"--[^\n]*", "", no_block)


def test_lint_sql_migrations_transactional_expand_contract_and_no_dynamic_sql():
    assert MIGRATIONS_DIR.is_dir(), f"missing migrations dir: {MIGRATIONS_DIR}"
    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    assert len(files) >= 4, f"expected at least 4 base migrations, found {[f.name for f in files]}"

    errors: list[str] = []
    for path in files:
        if not re.fullmatch(r"\d{4}_[a-z0-9_]+\.sql", path.name):
            errors.append(f"{path.name}: bad migration filename")
        raw = path.read_text(encoding="utf-8")
        first_lines = "\n".join(raw.splitlines()[:5])
        m_kind = re.search(r"kind:\s*(expand|contract)\b", first_lines, re.I)
        if not m_kind:
            errors.append(f"{path.name}: missing 'kind: expand|contract' header comment")
            kind = "expand"
        else:
            kind = m_kind.group(1).lower()

        cleaned = _strip_sql_comments(raw)

        # 1. No non-transactional statements
        for pat in _NON_TX_PATTERNS:
            if pat.search(cleaned):
                errors.append(f"{path.name}: forbidden non-transactional DDL ({pat.pattern})")

        # 2. Expand migrations may not drop/rename/retype tables or columns
        if kind == "expand":
            for pat in _EXPAND_FORBIDDEN_PATTERNS:
                if pat.search(cleaned):
                    errors.append(f"{path.name}: expand migration contains destructive DDL ({pat.pattern})")

        # 3. Inspect PL/pgSQL function bodies: no dynamic EXECUTE / format(, no RAISE with % value interpolation
        for idx, body in enumerate(_DOLLAR_BODY_RE.findall(cleaned), 1):
            if re.search(r"\bEXECUTE\b", body, re.I):
                errors.append(f"{path.name} body #{idx}: dynamic EXECUTE inside migration function")
            if re.search(r"\bformat\s*\(", body, re.I):
                errors.append(f"{path.name} body #{idx}: format() inside migration function")
            for m_raise in re.finditer(r"\bRAISE\s+(?:EXCEPTION|WARNING|NOTICE|INFO|LOG|DEBUG)\s+'([^']*)'", body, re.I):
                if "%" in m_raise.group(1):
                    errors.append(f"{path.name} body #{idx}: RAISE message interpolates values: {m_raise.group(0)!r}")

        # 4. Every SECURITY DEFINER function must set search_path = pg_catalog, pg_temp
        for m_sd in re.finditer(r"SECURITY\s+DEFINER\b(.*?)\$\$", cleaned, re.I | re.S):
            hdr = m_sd.group(1)
            if not re.search(r"SET\s+search_path\s*=\s*pg_catalog\s*,\s*pg_temp\b", hdr, re.I):
                errors.append(f"{path.name}: SECURITY DEFINER function missing SET search_path = pg_catalog, pg_temp")

    assert errors == [], "SQL migration lint violations:\n" + "\n".join(errors)


# ---------------------------------------------------------------------------
# 5. Invariant 13 runtime: Zero retired Enterprise XML state files when ON
# ---------------------------------------------------------------------------


def test_invariant_13_zero_enterprise_xml_state_files_when_enabled(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)

    try:
        # Exercise every Enterprise state domain: policy, roles, users, TOTP, sealed session, secrets, SA, events
        pol = policy.load_policy()
        pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, "mfa_enabled": True})
        policy.save_policy(pol)

        rbac.create_role("inv_role", "Invariant Role", sections={"spools": rbac.RO})
        admin = users.create_user("inv_admin", "administrator", password="Inv-Admin-Strong-91!")
        users.set_secret("ldap_bind_pw", "bind-secret-value")
        service_accounts.create_service_account("inv-sa", "viewer", expires_in_days=30, created_by="cli")

        tok, _ = enterprise_seal.seal_local_browser_session("inv_admin", "Inv-Admin-Strong-91!")
        assert sessions.validate_session(tok) is not None
        event_sink.emit("enterprise.policy_changed", {"type": "hub", "id": "policy"}, {"key": "rbac"})
    finally:
        helper_client.set_transport(None)

    found_xml: list[str] = []
    for base in (tmp_path / "etc" / "enterprise", tmp_path / "state" / "enterprise", tmp_path / "etc" / "root-mfa"):
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if p.name in RETIRED_XML_NAMES or (base.name == "root-mfa" and p.name in ("store.xml", "fails.xml")):
                found_xml.append(str(p.relative_to(tmp_path)))

    assert found_xml == [], f"retired Enterprise XML files were written while Enterprise is ON: {found_xml}"


def test_phishing_resistant_toggles_are_refused_while_no_provider_is_phishing_resistant(monkeypatch):
    """require_phishing_resistant_* is refused at save (policy and the helper's
    policy_set) while no registered provider is phishing-resistant; one registered provider lifts the refusal."""
    from spoolwarden.enterprise.auth import registry

    from types import SimpleNamespace

    plain = SimpleNamespace(id="plain_only", phishing_resistant=False)
    monkeypatch.setattr(registry, "all_providers", lambda: (plain,))
    for key in policy.PHISHING_RESISTANT_TOGGLES:
        asked = {"toggles": {key: True}}
        assert policy.phishing_resistant_toggle_problem(asked)
        assert policy.phishing_resistant_toggle_problem({"toggles": {key: False}}) is None
        with pytest.raises(policy.PolicyError):
            policy.validate_policy_change(asked, [])
        with pytest.raises(setup_helper.Refused) as exc:      # refused before any store access
            ops_enterprise_policy._enterprise_policy_set({"toggles": {key: True}})
        assert exc.value.status == 400 and exc.value.extra.get("field") == "toggles"
    phr = SimpleNamespace(id="phr_key", phishing_resistant=True)
    monkeypatch.setattr(registry, "all_providers", lambda: (plain, phr))
    assert policy.phishing_resistant_toggle_problem({"toggles": {policy.PHISHING_RESISTANT_TOGGLES[0]: True}}) is None

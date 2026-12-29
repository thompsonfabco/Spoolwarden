"""The kit server (non-root) must never open the root helper's database roles (`sw_helper_r` / `sw_helper_w`).

`pg_ident` maps those roles to root only (`enterprise/store/cluster.py` `_PG_IDENT_TEXT`), so on a real install a
kit-server path that opens `store.get("helper")` fails, while the trust-auth test cluster would let it through.
Two guards:

1. By construction, over the source: every module is taken as reachable from the kit server except the explicit
   root-only lists below (each with its reason). In every other module, each helper-role open must sit behind a
   root guard: inside `if <root check>:` (or the `else` of `if not <root check>:`), the matching branch of a
   `... if <root check> else ...`, or after `require_root(...)` / `if not <root check>: raise|return` earlier in
   the same block. A root check calls `_is_root`, `root_process` or `os.geteuid`; `in_helper_context` (the local
   factor providers' own guard) counts for the early exit form. The audit spool has one separately checked
   root-source arm. Its dispatch convention relies on trusted callers.
2. Against PostgreSQL with the production peer login and `pg_ident` map (`pg_ident_db`): the test process plays
   the kit server's OS user, the helper's roles are refused to it, and service-process paths fail closed before
   they would ask for them.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sw_pg import pg_ident_db  # noqa: F401 - the production pg_ident fixture (tools/testenv_plugin/sw_pg.py)

PKG = Path(__file__).resolve().parents[1] / "spoolwarden"

# Whole modules only root runs.
ROOT_ONLY_MODULES: dict[str, str] = {
    "helper/tx.py": "the root setup helper itself (filament-kit-setup@.service runs as root); the kit server "
                    "reaches it only over its socket (enterprise/auth/helper_client.py)",
    "helper/access.py": "the root setup helper's access gate (runs only in filament-kit-setup@.service as root)",
    "helper/_access_floors.py": "the root setup helper's floor checks (runs only in filament-kit-setup@.service as root)",
    "helper/_auth_factors.py": "the root setup helper's factor verifier (runs only in filament-kit-setup@.service as root)",
    "enterprise/root_mfa.py": "the root helper's own second-factor store (etc/root-mfa, root 0700); called from "
                              "spoolwarden.helper, the root CLI (cli.py enterprise reset-mfa) and the helper-verified "
                              "TOTP provider",
    "enterprise/store/admin_ops.py": "root `spoolwarden db ...` operations (upgrade, audit export, LDAP claim, their "
                                     "root events)",
    "enterprise/store/break_glass.py": "break-glass is set and cleared at the root command line only",
    "enterprise/store/cluster.py": "local cluster provisioning and the event import run by the root apply action",
}

# Single functions in shared modules that only root calls.
ROOT_ONLY_FUNCTIONS: dict[tuple[str, str], str] = {
    ("cli/cmd_config.py", "_set_keep_days"): "`config set` is a root command",
    ("cli/cmd_enterprise.py", "_enable_local_accounts"): "`enterprise enable-local-accounts` is a root command",
    ("cli/cmd_enterprise.py", "_reset_mfa"): "`enterprise reset-mfa` is a root command",
    ("cli/cmd_enterprise.py", "_rotate_master_key"): "`enterprise rotate-master-key` is a root command",
    ("cli/enterprise_key_anew.py", "_survey"): "`enterprise key-start-anew` is a root command",
    ("cli/enterprise_key_anew.py", "_set_aside"): "`enterprise key-start-anew` is a root command",
    ("cli/enterprise_key_anew.py", "_new_key"): "`enterprise key-start-anew` is a root command",
    ("cli/cmd_enterprise.py", "_clear_allowlist"): "`enterprise clear-allowlist` is a root command",
    ("cli/cmd_enterprise.py", "_revoke_all_sessions"): "`enterprise revoke-all-sessions` is a root command",
    ("cli/cmd_enterprise.py", "_passkey_list"): "`enterprise passkey list` is a root command",
    ("cli/cmd_enterprise.py", "_passkey_remove"): "`enterprise passkey remove` is a root command",
    ("cli/enterprise_ops.py", "_enterprise_key"): "`enterprise key-export / key-import / key-mode` are root commands",
    ("cli/enterprise_ops.py", "_enterprise_key_import"): "`enterprise key-import` is a root command",
    ("cli/enterprise_ops.py", "_enterprise_create_admin"): "`enterprise create-admin` is a root command",
    ("cli/enterprise_ops.py", "_enterprise_reset_password"): "`enterprise reset-password` is a root command",
    ("enterprise/policy/store.py", "save_policy"): "callers: cli.py and enterprise/db_cli.py (root); the Hub saves "
                                             "policy through the helper op enterprise_policy_set",
    ("enterprise/rbac.py", "create_role"): "no kit-server caller; the Hub uses the helper op enterprise_role_op",
    ("enterprise/rbac.py", "update_role"): "no kit-server caller; the Hub uses the helper op enterprise_role_op",
    ("enterprise/rbac.py", "delete_role"): "no kit-server caller; the Hub uses the helper op enterprise_role_op",
    ("plugins/print_management/usage_cutover.py", "_database_lists"): "`print-management inventory-authority` is a "
                                                                      "root command",
    ("enterprise/saml_auth.py", "ensure_sp_keypair"): "called only by spoolwarden.helper (enterprise_saml_sp_key)",
    ("enterprise/secrets_store.py", "set_config_secret"): "callers: users.set_secret, whose callers are root "
                                                          "(certs.cert_ca_bundle via spoolwarden.helper, the CLI)",
    ("enterprise/secrets_store.py", "delete_config_secret"): "callers: users.delete_secret (root, as above)",
    ("enterprise/secrets_store.py", "rotate_all_secrets"): "`enterprise rotate-key` at the root command line",
    ("enterprise/secrets_store.py", "finish_key_rotation"): "callers: rotate_all_secrets, the root "
                                                            "`rotate-master-key`, and the root key switches "
                                                            "(use_credential, use_key_file, install_kek)",
    ("enterprise/store/health/pg_checks.py", "_cleanup_expired_rows"): "the root maintenance run (`db maintain`, timer)",
    ("enterprise/store/health/pg_checks.py", "_emit_maintenance_event"): "the root maintenance run (`db maintain`, timer)",
    ("enterprise/auth/providers/password.py", "_verify_in_helper"): "called only after `in_helper_context()` "
                                                                    "in verify(); the kit forwards to the helper",
    ("enterprise/auth/providers/totp.py", "_verify_in_helper"): "as password.py",
    ("enterprise/auth/providers/recovery.py", "_verify_in_helper"): "as password.py",
    ("enterprise/auth/providers/webauthn.py", "helper_begin"): "called only by spoolwarden.helper (_auth_factors) as root",
    ("enterprise/auth/providers/webauthn.py", "helper_verify"): "called only by spoolwarden.helper (_auth_factors) as root",
    ("plugins/print_management/gateway/qualification.py", "gateway_qualification_command"): "root-only CLI subcommand (requires_root=True, checked via context._require_root())",
}

ROOT_CHECKS = frozenset({"_is_root", "root_process", "geteuid"})
EARLY_EXIT_CHECKS = ROOT_CHECKS | {"in_helper_context"}
ROOT_REQUIREMENTS = frozenset({"require_root", "_require_root"})


def _called(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn = sub.func
            if isinstance(fn, ast.Name):
                out.add(fn.id)
            elif isinstance(fn, ast.Attribute):
                out.add(fn.attr)
    return out


def _is_root_test(expr: ast.AST, checks: frozenset[str] = ROOT_CHECKS, flags: frozenset[str] = frozenset()) -> bool:
    """`flags`: local names the enclosing function assigned from a root check (`is_root = os.geteuid() == 0`)."""
    if isinstance(expr, ast.Name):
        return expr.id in flags
    return not isinstance(expr, ast.UnaryOp) and bool(_called(expr) & checks)


def _is_not_root_test(expr: ast.AST, checks: frozenset[str] = ROOT_CHECKS, flags: frozenset[str] = frozenset()) -> bool:
    if not (isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not)):
        return False
    if isinstance(expr.operand, ast.Name):
        return expr.operand.id in flags
    return bool(_called(expr.operand) & checks)


def _root_flags(func: ast.AST | None) -> frozenset[str]:
    if func is None:
        return frozenset()
    names: set[str] = set()
    for sub in ast.walk(func):
        if isinstance(sub, ast.Assign) and _is_root_test(sub.value):
            names.update(t.id for t in sub.targets if isinstance(t, ast.Name))
    return frozenset(names)


def _guard_statement(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        fn = stmt.value.func
        name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else ""
        return name in ROOT_REQUIREMENTS
    if isinstance(stmt, ast.If) and _is_not_root_test(stmt.test, EARLY_EXIT_CHECKS) and stmt.body:
        return isinstance(stmt.body[-1], (ast.Raise, ast.Return))
    return False


def _helper_constants(tree: ast.AST) -> list[ast.Constant]:
    """Every `"helper"` that names the store process: `get("helper")`, `get_store("helper")`, `process="helper"`,
    or a branch of a conditional passed as that argument."""
    found: list[ast.Constant] = []

    def take(arg: ast.AST) -> None:
        if isinstance(arg, ast.Constant) and arg.value == "helper":
            found.append(arg)
        elif isinstance(arg, ast.IfExp):
            take(arg.body)
            take(arg.orelse)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else ""
        if name in ("get", "get_store") and node.args:
            take(node.args[0])
        for kw in node.keywords:
            if kw.arg == "process":
                take(kw.value)
    return found


SPOOL = "enterprise/store/audit_spool.py"  # the one module whose root arm may name the helper role


def _spool_helper_arm(tree: ast.Module) -> ast.Constant:
    """Allow only the root arm reached by forwarding the validated source through the restore gate."""
    functions = {fn.name: fn for fn in tree.body if isinstance(fn, ast.FunctionDef)}
    public = functions["drain"]
    locked = functions["_drain_locked"]
    service = functions["drain_service_spool"]
    assert [ast.unparse(n.value) for n in tree.body if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "_VALID_SOURCES" for t in n.targets)] == ["('root', 'service')"]
    assert ast.unparse(public.args.kw_defaults[0]) == "'service'"
    check = public.body[1]  # first statement after the docstring
    assert isinstance(check, ast.If) and ast.unparse(check.test) == "source not in _VALID_SOURCES"
    assert isinstance(check.body[0], ast.Raise)
    for fn in (public, locked):
        assert not any(isinstance(n, ast.Name) and n.id == "source" and isinstance(n.ctx, ast.Store)
                       for n in ast.walk(fn))

    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
    forwards = [n for n in calls if n.func.id == "_drain_locked"]
    assert len(forwards) == 1 and forwards[0] in ast.walk(public)
    assert ast.unparse(forwards[0]) == "_drain_locked(source)"
    assert [ast.unparse(n) for n in calls if n.func.id == "drain" and n in ast.walk(service)] == [
        "drain(source='service')"]

    opens = [n for n in ast.walk(locked) if isinstance(n, ast.Call) and ast.unparse(n.func) == "get_store"]
    assert len(opens) == 1 and ast.unparse(opens[0]) == "get_store('helper' if source == 'root' else 'service')"
    arm = opens[0].args[0].body
    assert not _helper_constants(public) and _helper_constants(locked) == [arm]
    return arm


@pytest.mark.parametrize("before, after", [
    ('"helper" if source == "root" else "service"', '"helper"'),
    ('"helper" if source == "root" else "service"', '"service" if source == "root" else "helper"'),
    ('store = get_store(', 'get_store("helper")\n        store = get_store('),
    ('return drain(source="service")', 'return drain(source="root")'),
    ("return _drain_locked(source)", 'return _drain_locked("root")'),
    ("if source not in _VALID_SOURCES:", "if False:"),
])
def test_spool_rejects_changed_role_or_dispatch(before, after):
    source = (PKG / SPOOL).read_text(encoding="utf-8")
    assert before in source
    changed = ast.parse(source.replace(before, after))
    with pytest.raises(AssertionError):
        _spool_helper_arm(changed)


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    out: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            out[child] = parent
    return out


def _guarded(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    func = node
    while func in parents and not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        func = parents[func]
    flags = _root_flags(func if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) else None)
    child = node
    while child in parents:
        parent = parents[child]
        if isinstance(parent, ast.If):
            if any(s is child for s in parent.body) and _is_root_test(parent.test, flags=flags):
                return True
            if any(s is child for s in parent.orelse) and _is_not_root_test(parent.test, flags=flags):
                return True
        if isinstance(parent, ast.IfExp):
            if child is parent.body and _is_root_test(parent.test, flags=flags):
                return True
            if child is parent.orelse and _is_not_root_test(parent.test, flags=flags):
                return True
        for field in ("body", "orelse", "finalbody"):
            block = getattr(parent, field, None)
            if isinstance(block, list) and any(s is child for s in block):
                idx = next(i for i, s in enumerate(block) if s is child)
                if any(_guard_statement(s) for s in block[:idx]):
                    return True
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return False                    # a guard never crosses a function boundary
        child = parent
    return False


def _enclosing_functions(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> list[str]:
    names: list[str] = []
    cur = node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.append(cur.name)
    return names


def _modules() -> list[tuple[str, Path]]:
    out = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        if "/tests/" in f"/{rel}":
            continue
        out.append((rel, path))
    return out


def test_root_only_lists_name_real_code():
    """A stale entry would silently widen what the guard lets through."""
    for rel, reason in ROOT_ONLY_MODULES.items():
        assert reason.strip(), rel
        assert (PKG / rel).is_file(), f"root-only module {rel} does not exist"
    for (rel, fn), reason in ROOT_ONLY_FUNCTIONS.items():
        assert reason.strip(), (rel, fn)
        path = PKG / rel
        assert path.is_file(), f"root-only function's module {rel} does not exist"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        assert fn in names, f"root-only function {rel}:{fn} does not exist"


def test_service_reachable_code_never_opens_the_helper_role_unguarded():
    bad: list[str] = []
    for rel, path in _modules():
        if rel in ROOT_ONLY_MODULES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        spool_arm = _spool_helper_arm(tree) if rel == SPOOL else None
        consts = _helper_constants(tree)
        if not consts:
            continue
        parents = _parents(tree)
        for const in consts:
            if const is spool_arm or _guarded(const, parents):
                continue
            funcs = _enclosing_functions(const, parents)
            if any((rel, fn) in ROOT_ONLY_FUNCTIONS for fn in funcs):
                continue
            bad.append(f"{rel}:{const.lineno} in {funcs[0] if funcs else '<module>'}")
    assert not bad, (
        "the kit server (not root) can reach these helper-role opens; guard them with a root check, route them "
        "through the helper (enterprise/auth/helper_client.py), or list them as root-only with a reason:\n  "
        + "\n  ".join(bad)
    )


def test_pg_ident_refuses_the_helper_roles_to_the_kit_user(pg_cluster, pg_ident_db):  # noqa: F811
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_ident_db, user="sw_service_r")) as conn:
        assert conn.execute("SELECT current_user").fetchone()[0] == "sw_service_r"
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_ident_db, user="sw_service_w")) as conn:
        assert conn.execute("SELECT current_user").fetchone()[0] == "sw_service_w"
    for role in ("sw_helper_r", "sw_helper_w", "sw_owner", "sw_backup", "sw_inventory_r", "sw_inventory_w"):
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(pg_cluster.conninfo(dbname=pg_ident_db, user=role)).close()


def test_pg_ident_gives_the_inventory_account_its_two_roles_only():
    from spoolwarden.enterprise.store import cluster

    rows = [line.split() for line in cluster.render_pg_ident().splitlines() if line and not line.startswith("#")]
    assert {role for _map, account, role in rows if account == "spoolwarden-inventory"} == {"sw_inventory_r", "sw_inventory_w"}
    assert {account for _map, account, role in rows if role.startswith("sw_inventory_")} == {"spoolwarden-inventory"}


def test_service_process_paths_never_reach_the_helper_role(pg_ident_db, monkeypatch):  # noqa: F811
    from spoolwarden.enterprise import policy, scim, service_accounts, sessions, store, users
    from spoolwarden.enterprise.auth import helper_client
    from spoolwarden.enterprise.store.errors import PermissionDenied

    assert helper_client.root_process() is False

    # the helper process's own handles cannot connect under the production map
    with pytest.raises(Exception):
        with store.get("helper").read.helper():
            pass
    store.reset_for_tests()

    asked: list[str] = []
    real_get = store.get

    def spy(process="service"):
        asked.append(process)
        return real_get(process)

    monkeypatch.setattr(store, "get", spy)

    # the service read role works under the production map
    assert isinstance(policy.load_policy(), dict)
    # a session the database does not know: the service role answers, through RLS, and fails closed
    assert users.list_credentials("usr_nobody", session_token="not-a-session") == []
    with pytest.raises(PermissionDenied):
        users.get_user("usr_nobody", session_token="not-a-session")

    # no session, or a helper-only change: refused before any helper handle is asked for
    for call in (
        lambda: users.get_user("usr_nobody"),
        lambda: users.list_users(),
        lambda: users.find_external_user("oidc", "subject"),
        lambda: users.delete_user("usr_nobody"),
        lambda: users.clear_user_fails(None),
        lambda: sessions.list_sessions(),
        lambda: sessions.revoke_all_sessions(),
        lambda: sessions.clear_seals(all_seals=True),
        lambda: service_accounts.list_service_accounts(),
        lambda: service_accounts.revoke_service_account("sa_nobody"),
        lambda: scim.authenticate_scim("Bearer nothing"),
        lambda: scim.list_users_response(),
    ):
        with pytest.raises(PermissionDenied):
            call()

    assert "helper" not in asked, asked


def _seed_as_helper(pg_cluster, dbname: str, fn):
    """Seed rows the way the helper writes them: the superuser (trust, test harness only) becomes `sw_helper_w`
    for the session, so the database checks the helper role's own grants and context."""
    import psycopg

    from spoolwarden.enterprise.store.tx import Tx

    with psycopg.connect(pg_cluster.conninfo(dbname=dbname, user="postgres")) as conn:
        with conn.cursor() as cur:
            cur.execute("SET SESSION AUTHORIZATION sw_helper_w")
            cur.execute("SELECT ctx.begin_task('maintenance')")
            assert cur.fetchone()[0] is True
            out = fn(Tx(cur, read_only=False, context_kind="task", spool_source="root"))
        conn.commit()
    return out


def test_hub_sessions_route_for_an_aal1_admin_never_reaches_the_helper_role(pg_cluster, pg_ident_db,  # noqa: F811
                                                                           monkeypatch):
    """A Hub route driven end to end under the production pg_ident map: an administrator signed in at AAL 1 (an SSO
    or password-only sign-in) lists sessions through the service role under its own session. The helper's roles
    are never asked for, and the setup helper is not called."""
    import hashlib
    import secrets
    from datetime import datetime, timezone
    from unittest.mock import MagicMock

    from starlette.testclient import TestClient

    from spoolwarden import api, config, setup_page
    from spoolwarden.enterprise import sessions, store, users
    from spoolwarden.enterprise.store.repos import sessions as sessions_repo
    from spoolwarden.enterprise.store.repos import users as users_repo
    from spoolwarden.enterprise.store.types import PublicPolicyRow

    raw = secrets.token_urlsafe(32)

    def seed(tx):
        rec = users_repo.create_local(tx, username="alice", display_name="Alice", email="",
                                      role_id="administrator", phc=users._hash_password("a-long-password-1"))
        sid, sealed = sessions_repo.mint_local(
            tx, user_id=rec.id, token_hash=hashlib.sha256(raw.encode("utf-8")).digest(), kind="browser",
            client_type="hub", amr=("pwd",), aal=1, phishing_resistant=False,
            auth_time=datetime.now(timezone.utc), client_ip=None, user_agent="test",
        )
        assert sealed is False
        return sid

    session_id = _seed_as_helper(pg_cluster, pg_ident_db, seed)

    cfg = {"server_name": "Test Hub", "spoolman_url": "http://127.0.0.1:7912", "reads_per_day": 50,
           "modules": {"server": True, "enterprise": True}, "web": {"lan": ["127.0.0.0/8", "::1/128"]}}
    monkeypatch.setattr(config, "load", lambda: cfg)
    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "host_ok", lambda req, hosts=None: True)
    monkeypatch.setattr(setup_page.SetupPage, "_lan", lambda self, req: True)
    monkeypatch.setattr(setup_page.SetupPage, "_origin_ok", lambda self, req: True)
    monkeypatch.setattr(setup_page.SetupPage, "_step_up_check", staticmethod(lambda method, path, principal: None))
    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "_public_policy", lambda: PublicPolicyRow(
        version=1, toggles_on=frozenset({"multiuser_login", "rbac", "local_accounts"}),
        admins_local_only=False, active_admin_exists=True))

    helper_calls: list[dict] = []

    def fake_helper(req):
        helper_calls.append(dict(req))
        return {"ok": False, "status": 500, "error": "the helper is not part of this path"}

    asked: list[str] = []
    real_get = store.get

    def spy(process="service"):
        asked.append(process)
        return real_get(process)

    monkeypatch.setattr(store, "get", spy)
    app = api.create_app(MagicMock(), None, setup={"helper": fake_helper,
                                                   "hosts": lambda: {"testserver", "localhost", "127.0.0.1"}})
    with TestClient(app, base_url="https://testserver") as client:
        r = client.get("/setup/api/enterprise/sessions", headers={"cookie": f"{sessions.SESSION_COOKIE}={raw}"})
    assert r.status_code == 200, r.text
    assert session_id in {s.get("id") for s in r.json().get("sessions") or []}
    assert "helper" not in asked, asked
    assert not [c for c in helper_calls if c.get("op") != "check"], helper_calls


def test_hub_user_update_by_an_aal1_admin_reaches_the_helper(pg_cluster, pg_ident_db, monkeypatch):  # noqa: F811
    """Defect 2: an AAL-1 administrator's session sees only its own account (RLS), so the kit's subset pre-check
    cannot read the target; it is skipped and the helper, with its own subset rule, decides. Before, the route
    answered 404 without asking the helper."""
    import hashlib
    import secrets
    from datetime import datetime, timezone
    from unittest.mock import MagicMock

    from starlette.testclient import TestClient

    from spoolwarden import api, config, setup_page
    from spoolwarden.enterprise import sessions, store, users
    from spoolwarden.enterprise.store.repos import sessions as sessions_repo
    from spoolwarden.enterprise.store.repos import users as users_repo
    from spoolwarden.enterprise.store.types import PublicPolicyRow

    raw = secrets.token_urlsafe(32)

    def seed(tx):
        alice = users_repo.create_local(tx, username="alice", display_name="Alice", email="",
                                        role_id="administrator", phc=users._hash_password("a-long-password-1"))
        bob = users_repo.create_local(tx, username="bob", display_name="Bob", email="",
                                      role_id="administrator", phc=users._hash_password("a-long-password-2"))
        sessions_repo.mint_local(
            tx, user_id=alice.id, token_hash=hashlib.sha256(raw.encode("utf-8")).digest(), kind="browser",
            client_type="hub", amr=("pwd",), aal=1, phishing_resistant=False,
            auth_time=datetime.now(timezone.utc), client_ip=None, user_agent="test",
        )
        return bob.id

    bob_id = _seed_as_helper(pg_cluster, pg_ident_db, seed)

    cfg = {"server_name": "Test Hub", "spoolman_url": "http://127.0.0.1:7912", "reads_per_day": 50,
           "modules": {"server": True, "enterprise": True}, "web": {"lan": ["127.0.0.0/8", "::1/128"]}}
    monkeypatch.setattr(config, "load", lambda: cfg)
    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "host_ok", lambda req, hosts=None: True)
    monkeypatch.setattr(setup_page.SetupPage, "_lan", lambda self, req: True)
    monkeypatch.setattr(setup_page.SetupPage, "_origin_ok", lambda self, req: True)
    monkeypatch.setattr(setup_page.SetupPage, "_step_up_check", staticmethod(lambda method, path, principal: None))
    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "_public_policy", lambda: PublicPolicyRow(
        version=1, toggles_on=frozenset({"multiuser_login", "rbac", "local_accounts"}),
        admins_local_only=False, active_admin_exists=True))

    helper_calls: list[dict] = []

    def fake_helper(req):
        helper_calls.append(dict(req))
        if req.get("op") == "enterprise_user_op":
            return {"ok": True, "status": 200, "user": {"id": req.get("user_id"), "display_name": "Bob B"}}
        return {"ok": True, "status": 200}

    asked: list[str] = []
    real_get = store.get

    def spy(process="service"):
        asked.append(process)
        return real_get(process)

    monkeypatch.setattr(store, "get", spy)
    app = api.create_app(MagicMock(), None, setup={"helper": fake_helper,
                                                   "hosts": lambda: {"testserver", "localhost", "127.0.0.1"}})
    with TestClient(app, base_url="https://testserver") as client:
        r = client.post(f"/setup/api/enterprise/users/{bob_id}", json={"display_name": "Bob B"},
                        headers={"cookie": f"{sessions.SESSION_COOKIE}={raw}"})
    assert r.status_code != 404, r.text
    reached = [c for c in helper_calls if c.get("op") == "enterprise_user_op" and c.get("action") == "update"]
    assert reached and reached[0].get("user_id") == bob_id, helper_calls
    assert "helper" not in asked, asked

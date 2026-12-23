"""Tests for Enterprise PostgreSQL storage core runtime.

Covers lazy psycopg import, shared frozen row types, error translation, database.xml
parsing & remote validation delegation, pool specs, §7.7 start-up self-check,
ReadHandle/WriteHandle contexts, Tx commit-time event queue (§8.4), AST SQL lint,
and live PostgreSQL integration via sw_pg fixtures.
"""
from __future__ import annotations

import ast
import dataclasses
import hashlib
import subprocess
import sys
import types as pytypes
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from spoolwarden.enterprise import store as store_pkg
from spoolwarden.enterprise.store import (
    ConstraintViolation,
    PermissionDenied,
    ReadHandle,
    RestorePendingError,
    RoleCheckError,
    SchemaIncompatibleError,
    Store,
    StoreError,
    StoreUnavailable,
    Tx,
    WriteHandle,
    conninfo,
    errors,
    pool,
    types,
)

_STORE_DIR = Path(store_pkg.__file__).resolve().parent
_WP03_MODULES = (
    "__init__.py",
    "types.py",
    "errors.py",
    "conninfo.py",
    "handles.py",
    "tx.py",
    "pool.py",
)


class _FakePgError(Exception):
    """Fake database exception mimicking psycopg error attributes without importing psycopg."""

    __module__ = "psycopg.errors"

    def __init__(self, message: str, *, sqlstate: str | None = None, constraint: str = "") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        self.diag = pytypes.SimpleNamespace(constraint_name=constraint)


class _FakeOperationalError(_FakePgError):
    __module__ = "psycopg"


_FakeOperationalError.__name__ = "OperationalError"


class _FakePoolTimeout(Exception):
    __module__ = "psycopg_pool"


_FakePoolTimeout.__name__ = "PoolTimeout"


class _FakeCursor:
    """In-memory scripted cursor recording executed SQL statements and parameters."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.executed: list[tuple[str, Any]] = []
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def execute(self, sql_text: str, params: Any = None) -> None:
        self.executed.append((sql_text, params))
        result = self._handler(sql_text, params)
        if result is None:
            self._rows = []
        else:
            self._rows = list(result)

    def fetchone(self) -> tuple[Any, ...] | None:
        if not self._rows:
            return None
        return self._rows.pop(0)

    def fetchall(self) -> list[tuple[Any, ...]]:
        out = list(self._rows)
        self._rows.clear()
        return out


class _FakeConn:
    """In-memory fake connection tracking commits and rollbacks."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.committed = 0
        self.rolled_back = 0
        self.closed = False
        self.cursors: list[_FakeCursor] = []

    def cursor(self) -> _FakeCursor:
        cur = _FakeCursor(self._handler)
        self.cursors.append(cur)
        return cur

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1

    def close(self) -> None:
        self.closed = True


class _FakeConnector:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn
        self.self_check_info = None

    @contextmanager
    def connection(self):
        yield self._conn

    def stats(self) -> dict[str, int]:
        return {"used": 0, "max": 1}

    def close(self) -> None:
        self._conn.close()


def _sample_user_tuple(
    *,
    session_id: str = "ses_0123456789abcdef",
    user_id: str = "usr_0123456789abcdef",
    username: str = "alice",
    restrictions: list[str] | None = None,
) -> tuple[Any, ...]:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    return (
        session_id,
        user_id,
        username,
        "local",
        "admin",
        True,
        "browser",
        "hub",
        "local",
        ["pwd", "otp"],
        2,
        False,
        now,
        now + timedelta(hours=1),
        now + timedelta(hours=8),
        True,
        True,
        restrictions if restrictions is not None else [],
        1,
    )


def _local_cfg() -> conninfo.DatabaseConfig:
    return conninfo.parse_database_xml(
        '<enterprise-database version="1">'
        '  <server mode="local" cluster="spoolwarden" major="16" '
        '          socket_dir="/run/spoolwarden-db" port="5433" dbname="spoolwarden"/>'
        "</enterprise-database>"
    )


# ---------------------------------------------------------------------------
# 1. Lazy psycopg import & AST static SQL lint
# ---------------------------------------------------------------------------


def test_store_imports_never_load_psycopg_eagerly() -> None:
    """Importing enterprise.store and all its submodules must never import psycopg."""
    server_root = Path(__file__).resolve().parents[1]
    script = (
        "import sys\n"
        "import spoolwarden.enterprise.store as s\n"
        "from spoolwarden.enterprise.store import types, errors, conninfo, handles, tx, pool\n"
        "assert 'psycopg' not in sys.modules, 'psycopg eagerly imported'\n"
        "assert 'psycopg_pool' not in sys.modules, 'psycopg_pool eagerly imported'\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(server_root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "OK" in proc.stdout


def test_wp03_modules_ast_no_top_level_psycopg_and_literal_sql_only() -> None:
    """Verify the store modules have no top-level psycopg imports and only literal SQL executes."""
    for filename in _WP03_MODULES:
        src_path = _STORE_DIR / filename
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))

        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("psycopg"), f"top-level import in {filename}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("psycopg"), f"top-level from-import in {filename}"

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
                and node.args
            ):
                arg0 = node.args[0]
                assert isinstance(arg0, ast.Constant) and isinstance(arg0.value, str), (
                    f"non-literal execute() in {filename}:{node.lineno}: {ast.dump(arg0)}"
                )


# ---------------------------------------------------------------------------
# 2. Shared frozen types & error hierarchy
# ---------------------------------------------------------------------------


def test_all_contract_dataclasses_present_and_frozen() -> None:
    expected_classes = (
        "PublicPolicyRow",
        "UserRow",
        "ServiceAccountAuthRow",
        "UserRecord",
        "SessionRecord",
        "PkceExchangeResult",
        "UpsertFederatedResult",
        "AttemptReserveResult",
        "PendingRow",
        "SigninProofRow",
        "SamlRequestRow",
        "OidcFlowRow",
        "RoleRecord",
        "PolicyDocumentRecord",
        "ServiceAccountRecord",
        "AcmeAccountRow",
        "EventRecord",
        "ConditionRecord",
        "ChainHeadRecord",
        "SiemTargetRecord",
        "BackupSpec",
        "DumpManifest",
        "RestoreResult",
        "DrillResult",
        "MaintenanceReport",
        "ClusterInfo",
    )
    for name in expected_classes:
        cls = getattr(types, name)
        assert dataclasses.is_dataclass(cls), f"{name} must be a dataclass"
        assert cls.__dataclass_params__.frozen is True, f"{name} must be frozen"

    assert len(dataclasses.fields(types.UserRow)) == 19
    assert types.ProcessName is not None
    assert types.Consistency is not None

    row = types.PublicPolicyRow(
        version=1,
        toggles_on=frozenset({"multiuser_login"}),
        admins_local_only=False,
        active_admin_exists=True,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        row.version = 2  # type: ignore[misc]

    with pytest.raises(ValueError):
        types.require_utc(datetime(2026, 11, 29, 12, 0))
    aware = types.require_utc(datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc))
    assert aware.tzinfo == timezone.utc


def test_error_hierarchy_and_translation() -> None:
    assert issubclass(StoreError, RuntimeError)
    assert issubclass(StoreUnavailable, StoreError)
    assert issubclass(RestorePendingError, StoreUnavailable)
    assert issubclass(SchemaIncompatibleError, StoreError)
    assert issubclass(RoleCheckError, StoreError)
    assert issubclass(ConstraintViolation, StoreError)
    assert issubclass(PermissionDenied, StoreError)

    assert isinstance(errors.translate_db_error(_FakePgError("denied", sqlstate="42501")), PermissionDenied)
    cv = errors.translate_db_error(_FakePgError("dup", sqlstate="23505", constraint="u_uq"))
    assert isinstance(cv, ConstraintViolation)
    assert cv.sqlstate == "23505"
    assert cv.constraint == "u_uq"
    assert isinstance(errors.translate_db_error(_FakePgError("lock", sqlstate="55P03")), StoreUnavailable)
    assert isinstance(errors.translate_db_error(_FakePgError("timeout", sqlstate="57014")), StoreUnavailable)
    assert isinstance(errors.translate_db_error(_FakeOperationalError("down")), StoreUnavailable)
    assert isinstance(errors.translate_db_error(_FakePoolTimeout("exhausted")), StoreUnavailable)
    assert errors.translate_db_error(ValueError("app bug")) is None


# ---------------------------------------------------------------------------
# 3. conninfo.py: XML parsing, prepare_threshold hook, remote delegation
# ---------------------------------------------------------------------------


def test_conninfo_local_and_prepare_threshold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    with pytest.raises(StoreUnavailable):
        conninfo.load_config()

    ent_dir = tmp_path / "enterprise"
    ent_dir.mkdir(parents=True)
    db_xml = ent_dir / "database.xml"
    db_xml.write_text(
        '<enterprise-database version="1">'
        '  <server mode="local" cluster="spoolwarden" major="16" '
        '          socket_dir="/run/spoolwarden-db" port="5433" dbname="spoolwarden" '
        '          prepare_threshold="none"/>'
        "</enterprise-database>",
        encoding="utf-8",
    )

    cfg = conninfo.load_config()
    assert cfg.mode == "local"
    assert cfg.port == 5433
    assert cfg.socket_dir == "/run/spoolwarden-db"
    assert cfg.roles["service_r"] == "sw_service_r"
    assert cfg.prepare_threshold is None
    assert conninfo.build_connect_kwargs(cfg, "service_r") == {"prepare_threshold": None}
    assert conninfo.build_connect_kwargs(cfg, "service_r", prepare_threshold=0) == {"prepare_threshold": 0}

    params = conninfo.build_conninfo_params(cfg, "service_w")
    assert params["host"] == "/run/spoolwarden-db"
    assert params["user"] == "sw_service_w"
    assert params["application_name"] == "spoolwarden-service_w"
    assert params["connect_timeout"] == "5"


def test_conninfo_rejects_duplicate_roles_and_bad_xml() -> None:
    with pytest.raises(RoleCheckError):
        conninfo.parse_database_xml("<not-valid-xml")

    with pytest.raises(RoleCheckError):
        conninfo.parse_database_xml(
            '<enterprise-database version="1"><server mode="bogus"/></enterprise-database>'
        )

    with pytest.raises(RoleCheckError) as exc_info:
        conninfo.parse_database_xml(
            '<enterprise-database version="1">'
            '  <server mode="local" socket_dir="/run/sw" port="5433" dbname="sw"/>'
            '  <roles service_r="shared_role" service_w="shared_role"/>'
            "</enterprise-database>"
        )
    assert exc_info.value.check == "shared_role"


def test_conninfo_remote_delegates_all_refusals_to_remote_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from spoolwarden.enterprise.store import server_ca
    monkeypatch.setattr(server_ca, "require", lambda: "/etc/ca-copy.pem")    # no CA here
    calls: list[dict[str, Any]] = []

    def fake_validate(cfg, *, server_version_num=None, server_encoding=None, role_attrs=None):
        calls.append({
            "cfg": dict(cfg),
            "server_version_num": server_version_num,
            "server_encoding": server_encoding,
            "role_attrs": role_attrs,
        })
        if cfg.get("sslmode") != "verify-full":
            raise RoleCheckError("sslmode must be verify-full", check="sslmode")
        if cfg.get("sslrootcert") in ("", "system"):
            raise RoleCheckError("sslrootcert cannot be missing or system", check="sslrootcert")
        if cfg.get("require_auth") in ("password", "md5"):
            raise RoleCheckError("weak auth refused", check="auth")

    fake_remote = pytypes.ModuleType("spoolwarden.enterprise.store.remote")
    fake_remote.validate_remote_config = fake_validate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "spoolwarden.enterprise.store.remote", fake_remote)
    monkeypatch.setattr(store_pkg, "remote", fake_remote, raising=False)

    # Refusals propagate from remote.validate_remote_config.
    with pytest.raises(RoleCheckError, match="verify-full"):
        conninfo.parse_database_xml(
            '<enterprise-database version="1">'
            '  <server mode="remote" host="pg.example" port="5432" dbname="sw" '
            '          sslmode="require" sslrootcert="/etc/ca.pem" auth="cert"/>'
            "</enterprise-database>"
        )

    with pytest.raises(RoleCheckError, match="system"):
        conninfo.parse_database_xml(
            '<enterprise-database version="1">'
            '  <server mode="remote" host="pg.example" port="5432" dbname="sw" '
            '          sslmode="verify-full" sslrootcert="system" auth="cert"/>'
            "</enterprise-database>"
        )

    with pytest.raises(RoleCheckError, match="weak auth"):
        conninfo.parse_database_xml(
            '<enterprise-database version="1">'
            '  <server mode="remote" host="pg.example" port="5432" dbname="sw" '
            '          sslmode="verify-full" sslrootcert="/etc/ca.pem" auth="md5"/>'
            "</enterprise-database>"
        )

    # Valid cert config builds full §7.5 libpq params and uses CREDENTIALS_DIRECTORY when present.
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    (cred_dir / "db_r.crt").write_text("cert", encoding="utf-8")
    (cred_dir / "db_r.key").write_text("key", encoding="utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))

    cfg = conninfo.parse_database_xml(
        '<enterprise-database version="1">'
        '  <server mode="remote" host="pg1.corp.example" hostaddr="10.20.0.15" port="5432" '
        '          dbname="spoolwarden_hub" sslmode="verify-full" '
        '          sslrootcert="/etc/filament-kit/enterprise/db/ca.pem" auth="cert" min_tls="TLSv1.3"/>'
        '  <roles service_r="hub_service_r" service_w="hub_service_w" web_r="hub_web_r" '
        '         helper_r="hub_helper_r" helper_w="hub_helper_w" owner="hub_owner" '
        '         backup="hub_backup" views="hub_views" ctx="hub_ctx" mint="hub_mint" api="hub_api" '
        '         inventory_r="hub_inventory_r" inventory_w="hub_inventory_w"/>'
        "</enterprise-database>"
    )
    params = conninfo.build_conninfo_params(cfg, "service_r")
    assert params["host"] == "pg1.corp.example"
    assert params["hostaddr"] == "10.20.0.15"
    assert params["sslmode"] == "verify-full"
    assert params["ssl_min_protocol_version"] == "TLSv1.3"
    assert params["gssencmode"] == "disable"
    assert params["target_session_attrs"] == "primary"
    for role in conninfo.LOGIN_ROLE_KEYS:
        aliased = conninfo.build_conninfo_params(cfg, role)
        assert aliased["user"] == f"hub_{role}"
        expected = "read-write" if role in ("service_w", "helper_w", "owner", "inventory_w") else "primary"
        assert aliased["target_session_attrs"] == expected
    assert params["require_auth"] == "none"
    assert params["sslcert"] == str(cred_dir / "db_r.crt")
    assert params["sslkey"] == str(cred_dir / "db_r.key")
    assert len(calls) >= 2

    # Valid scram-sha-256 config sets channel_binding=require and passfile.
    cfg_scram = conninfo.parse_database_xml(
        '<enterprise-database version="1">'
        '  <server mode="remote" host="pg1.corp.example" port="5432" dbname="sw" '
        '          sslmode="verify-full" sslrootcert="/etc/ca.pem" auth="scram-sha-256"/>'
        "</enterprise-database>"
    )
    scram_params = conninfo.build_conninfo_params(cfg_scram, "helper_w")
    assert scram_params["require_auth"] == "scram-sha-256"
    assert scram_params["channel_binding"] == "require"
    assert scram_params["passfile"].endswith("helper_w.pass")


# ---------------------------------------------------------------------------
# 4. pool.py: pool specs & §7.7 start-up self-check
# ---------------------------------------------------------------------------


def test_pool_specs_match_contract() -> None:
    svc_r, svc_w = pool.POOL_SPECS["service"]
    assert svc_r.pooled and svc_r.max_size == 6 and svc_r.timeout == 2.0
    assert svc_w is not None and svc_w.pooled and svc_w.max_size == 4 and svc_w.timeout == 2.0

    web_r, web_w = pool.POOL_SPECS["web"]
    assert web_r.pooled and web_r.max_size == 3
    assert web_w is None

    for proc in ("helper", "owner", "backup"):
        r_spec, w_spec = pool.POOL_SPECS[proc]
        assert not r_spec.pooled and r_spec.max_size == 1
        if proc == "backup":
            assert w_spec is None
        else:
            assert w_spec is not None and not w_spec.pooled and w_spec.max_size == 1


from spoolwarden.enterprise.store import migrate as _migrate  # noqa: E402 - the bundled schema version below

_SCHEMA_VERSION = _migrate.schema_requirement()[0]  # schema version this release requires


def _make_self_check_conn(
    *,
    pending_row: tuple[str, str] | None = None,
    cur_user: str = "sw_service_r",
    sess_user: str = "sw_service_r",
    version_num: int = 160004,
    encoding: str = "UTF8",
    flags: tuple[bool, bool, bool, bool, bool] = (False, False, False, False, False),
    owns_objects: bool = False,
    member_of: str | None = None,
    process_role: str | None = "sw_service_r",
    schema_state: tuple[int, int] | None = (_SCHEMA_VERSION, 4),
) -> _FakeConn:
    def handler(sql_text: str, params: Any):
        if "restore_state.restore_pending" in sql_text:
            return [pending_row] if pending_row is not None else []
        if "pg_catalog.pg_roles" in sql_text and "server_version_num" in sql_text:
            return [(cur_user, sess_user, version_num, encoding, *flags)]
        if "pg_class" in sql_text and "pg_proc" in sql_text:
            return [(owns_objects,)]
        if "pg_has_role" in sql_text:
            return [(member_of,)] if member_of is not None else []
        if "ops.process_role" in sql_text:
            return [(process_role,)] if process_role is not None else []
        if "ops.schema_state" in sql_text:
            return [schema_state] if schema_state is not None else []
        raise AssertionError(f"unexpected SQL in self-check: {sql_text}")

    return _FakeConn(handler)


def test_self_check_passes_and_enforces_every_refusal(tmp_path: Path) -> None:
    cfg = _local_cfg()
    marker = tmp_path / "restore-pending.xml"

    # Happy path
    conn = _make_self_check_conn()
    info = pool.run_self_check(conn, cfg, "service_r", restore_pending_file=marker)
    assert info.role_name == "sw_service_r"
    assert info.server_version_num == 160004
    assert info.schema_version == _SCHEMA_VERSION
    assert conn.rolled_back == 1

    # Host restore-pending.xml file present -> RestorePendingError before touching DB
    marker.write_text('<restore-pending restore_id="r1" step="schema"/>', encoding="utf-8")
    conn_unused = _FakeConn(lambda s, p: (_ for _ in ()).throw(AssertionError("should not query DB")))
    with pytest.raises(RestorePendingError) as exc_file:
        pool.run_self_check(conn_unused, cfg, "service_r", restore_pending_file=marker)
    assert exc_file.value.step == "schema"
    assert exc_file.value.restore_id == "r1"
    marker.unlink()

    # DB restore_state.restore_pending row present -> RestorePendingError
    with pytest.raises(RestorePendingError) as exc_row:
        pool.run_self_check(
            _make_self_check_conn(pending_row=("r2", "loaded")),
            cfg,
            "service_r",
            restore_pending_file=marker,
        )
    assert exc_row.value.step == "loaded"
    assert exc_row.value.restore_id == "r2"

    # current_user / session_user mismatch
    with pytest.raises(RoleCheckError) as exc_user:
        pool.run_self_check(
            _make_self_check_conn(cur_user="sw_service_w", sess_user="sw_service_w"),
            cfg,
            "service_r",
            restore_pending_file=marker,
        )
    assert exc_user.value.check == "current_user"

    # Every forbidden pg_roles flag
    for idx in range(5):
        bad = [False] * 5
        bad[idx] = True
        with pytest.raises(RoleCheckError) as exc_flag:
            pool.run_self_check(
                _make_self_check_conn(flags=tuple(bad)),  # type: ignore[arg-type]
                cfg,
                "service_r",
                restore_pending_file=marker,
            )
        assert exc_flag.value.check == "role_privileges"

    # Server version < 16
    with pytest.raises(RoleCheckError) as exc_ver:
        pool.run_self_check(
            _make_self_check_conn(version_num=150008),
            cfg,
            "service_r",
            restore_pending_file=marker,
        )
    assert exc_ver.value.check == "server_version"

    # Non-UTF8 encoding
    with pytest.raises(RoleCheckError) as exc_enc:
        pool.run_self_check(
            _make_self_check_conn(encoding="SQL_ASCII"),
            cfg,
            "service_r",
            restore_pending_file=marker,
        )
    assert exc_enc.value.check == "server_encoding"

    # Owns objects refused for runtime role, allowed for owner
    with pytest.raises(RoleCheckError) as exc_own:
        pool.run_self_check(
            _make_self_check_conn(owns_objects=True),
            cfg,
            "service_r",
            restore_pending_file=marker,
        )
    assert exc_own.value.check == "owns_nothing"

    owner_conn = _make_self_check_conn(cur_user="sw_owner", sess_user="sw_owner", owns_objects=True)
    owner_info = pool.run_self_check(owner_conn, cfg, "owner", restore_pending_file=marker)
    assert owner_info.role_name == "sw_owner"

    # Member of another configured role
    with pytest.raises(RoleCheckError) as exc_mem:
        pool.run_self_check(
            _make_self_check_conn(member_of="sw_service_w"),
            cfg,
            "service_r",
            restore_pending_file=marker,
        )
    assert exc_mem.value.check == "role_membership"

    # ops.process_role mismatch
    with pytest.raises(RoleCheckError) as exc_pr:
        pool.run_self_check(
            _make_self_check_conn(process_role="sw_other"),
            cfg,
            "service_r",
            restore_pending_file=marker,
        )
    assert exc_pr.value.check == "process_role"

    # Schema too old and too new
    with pytest.raises(SchemaIncompatibleError) as exc_old:
        pool.run_self_check(
            _make_self_check_conn(schema_state=(3, 3)),
            cfg,
            "service_r",
            restore_pending_file=marker,
        )
    assert exc_old.value.actual == 3

    future_version = info.schema_version + 1
    with pytest.raises(SchemaIncompatibleError) as exc_new:
        pool.run_self_check(
            _make_self_check_conn(schema_state=(future_version, future_version)),
            cfg,
            "service_r",
            restore_pending_file=marker,
        )
    assert exc_new.value.compatible_from == future_version


def test_self_check_hands_a_remote_server_to_the_delegate_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The check after connecting (§7.5) is the delegate's: its refusal ends the self-check, local mode never asks it."""
    remote = conninfo.parse_database_xml(
        '<enterprise-database version="1">'
        '  <server mode="remote" host="pg1.corp.example" hostaddr="10.20.0.15" port="5432" dbname="sw" '
        '          sslmode="verify-full" sslrootcert="/etc/ca.pem" auth="scram-sha-256"/>'
        "</enterprise-database>"
    )
    asked: list[dict[str, Any]] = []   # what each call of the delegate check was given

    def refuse(raw, *, server_version_num=None, server_encoding=None, role_attrs=None):
        asked.append({"version": server_version_num, "encoding": server_encoding, "attrs": role_attrs})
        raise RoleCheckError("the delegate check refused this server", check="delegate_test")

    monkeypatch.setattr(conninfo, "_validate_remote_delegate", refuse)
    marker = tmp_path / "restore-pending.xml"        # absent: no restore is pending
    role = remote.roles["service_r"]
    conn = _make_self_check_conn(cur_user=role, sess_user=role, process_role=role)
    with pytest.raises(RoleCheckError) as refused:
        pool.run_self_check(conn, remote, "service_r", restore_pending_file=marker)
    assert refused.value.check == "delegate_test"
    assert len(asked) == 1 and asked[0]["version"] == 160004 and asked[0]["encoding"] == "UTF8"
    assert asked[0]["attrs"]["role_key"] == "service_r" and asked[0]["attrs"]["current_user"] == role

    asked.clear()
    pool.run_self_check(_make_self_check_conn(), _local_cfg(), "service_r", restore_pending_file=marker)
    assert asked == []                                # a local server is not asked


# ---------------------------------------------------------------------------
# 5. ReadHandle, WriteHandle & Tx commit-time event queue (§8.4)
# ---------------------------------------------------------------------------


def test_read_and_write_handles_contexts_and_refusals() -> None:
    tok = hashlib.sha256(b"session-token").digest()
    user_tuple = _sample_user_tuple()

    def handler(sql_text: str, params: Any):
        if "ctx.public_policy" in sql_text:
            return [(3, ["multiuser_login", "rbac"], True, True)]
        if "ctx.begin_user" in sql_text:
            return [user_tuple] if params == (tok,) else []
        if "ctx.begin_service_account" in sql_text:
            return [("sa_0123456789abcdef", "operator")] if params == (tok, "10.0.0.1") else []
        if "ctx.begin_setup_code" in sql_text:
            return [(params == (tok, "10.0.0.1"),)]
        if "ctx.begin_device" in sql_text:
            return [("device_reader",)] if params == ("reader_role",) else [(None,)]
        if "ctx.begin_task" in sql_text:
            return [(params == ("maintenance",),)]
        return []

    r_conn = _FakeConn(handler)
    r_handle = ReadHandle(_FakeConnector(r_conn), process="service")

    pp = r_handle.public_policy()
    assert pp.version == 3
    assert pp.toggles_on == frozenset({"multiuser_login", "rbac"})
    assert pp.admins_local_only is True
    assert pp.active_admin_exists is True

    with r_handle.user(tok, consistency="lagging") as (tx, urow):
        assert urow is not None
        assert urow.session_id == "ses_0123456789abcdef"
        assert urow.amr == ("pwd", "otp")
        with pytest.raises(PermissionDenied):
            tx.event("auth.login", {"type": "hub", "id": "", "name": ""}, {"type": "user", "id": "u", "name": "a"})

    with r_handle.user(b"\x00" * 32) as (_tx, urow):
        assert urow is None

    with pytest.raises(ValueError):
        with r_handle.user(tok, consistency="invalid"):  # type: ignore[arg-type]
            pass

    with r_handle.service_account(tok, "10.0.0.1") as (_tx, sa_row):
        assert sa_row is not None and sa_row.service_account_id == "sa_0123456789abcdef"

    with r_handle.setup_code(tok, "10.0.0.1") as (_tx, ok):
        assert ok is True
    with r_handle.setup_code(tok, "10.0.0.2") as (_tx, ok):
        assert ok is False

    with r_handle.device("reader_role") as (_tx, role_id):
        assert role_id == "device_reader"

    with r_handle.helper() as tx:
        assert tx.context_kind == "task"
    assert ("SELECT ctx.begin_task(%s)", ("maintenance",)) in r_conn.cursors[-1].executed

    with pytest.raises(PermissionDenied):
        with r_handle.task("forbidden_task"):
            pass

    # WriteHandle checks
    w_conn = _FakeConn(handler)
    w_handle = WriteHandle(_FakeConnector(w_conn), process="helper")

    with w_handle.user(tok, expected_session_id="ses_0123456789abcdef", expected_user_id="usr_0123456789abcdef") as (_tx, urow):
        assert urow.username == "alice"
    assert w_conn.committed == 1

    # Refusal on unknown token
    with pytest.raises(PermissionDenied):
        with w_handle.user(b"\x00" * 32):
            pass

    # Refusal on expected_session_id mismatch
    with pytest.raises(PermissionDenied):
        with w_handle.user(tok, expected_session_id="ses_different"):
            pass

    # Refusal on expected_user_id mismatch
    with pytest.raises(PermissionDenied):
        with w_handle.user(tok, expected_user_id="usr_different"):
            pass

    # Helper write opens ctx.begin_task('maintenance')
    with w_handle.helper() as tx:
        assert tx.context_kind == "task"
    assert ("SELECT ctx.begin_task(%s)", ("maintenance",)) in w_conn.cursors[-1].executed


def test_tx_event_validation_sanitization_and_commit_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    spooled: list[dict[str, Any]] = []
    fake_spool = pytypes.ModuleType("spoolwarden.enterprise.store.audit_spool")

    def _record_spool(**kwargs):
        spooled.append(kwargs)
        return kwargs.get("spool_id") or uuid4()

    fake_spool.spool_event = _record_spool  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "spoolwarden.enterprise.store.audit_spool", fake_spool)
    monkeypatch.setattr(store_pkg, "audit_spool", fake_spool, raising=False)

    # 1. Validation: reject 'raises'/'clears', reject naive datetime, truncate & strip bad chars.
    cur_val = _FakeCursor(lambda s, p: [])
    tx_val = Tx(cur_val, read_only=False, context_kind="task")
    with pytest.raises(ValueError, match="raised"):
        tx_val.event(
            "spool.low",
            {"type": "spool", "id": "1", "name": "s1"},
            {"type": "hub", "id": "", "name": ""},
            condition=("spool-low:1", "raises"),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="cleared"):
        tx_val.event(
            "spool.ok",
            {"type": "spool", "id": "1", "name": "s1"},
            {"type": "hub", "id": "", "name": ""},
            condition=("spool-low:1", "clears"),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="UTC"):
        tx_val.event(
            "auth.login",
            {"type": "hub", "id": "", "name": ""},
            {"type": "user", "id": "usr_1", "name": "a"},
            at=datetime(2026, 11, 29, 12, 0),
        )

    long_name = "x" * 1050 + "\x00bad"
    tx_val.event(
        "spool.low",
        {"type": "spool", "id": "1", "name": long_name},
        {"type": "hub", "id": "", "name": "hub\x07"},
        data={"grams": 12, "skip": None},
        condition=("spool-low:1", "raised"),
        at=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
    )
    queued = tx_val._queued[0]
    assert len(queued.subject["name"]) == 1000
    assert queued.subject["name"].endswith("\u2026")
    assert "\x00" not in queued.subject["name"]
    assert "\x07" not in queued.actor["name"]
    assert queued.condition_arr == ["spool-low:1", "raised"]
    assert queued.value_names == ["grams"]
    assert queued.value_values == ["12"]

    # 2. Happy path: events queued during body are flushed LAST after body SQL, calling kind_security once.
    def happy_handler(sql_text: str, params: Any):
        if "ctx.begin_task" in sql_text:
            return [(True,)]
        if "api.kind_security" in sql_text:
            return [("auth.login", True), ("spool.moved", False)]
        if "api.event_append" in sql_text:
            return [(42,)]
        return []

    conn = _FakeConn(happy_handler)
    wh = WriteHandle(_FakeConnector(conn), process="service")
    with wh.task("signin") as tx:
        tx.event("auth.login", {"type": "hub", "id": "", "name": ""}, {"type": "user", "id": "u", "name": "a"})
        tx.cur.execute("SELECT 1")
        tx.event("spool.moved", {"type": "spool", "id": "1", "name": "s"}, {"type": "user", "id": "u", "name": "a"})

    sqls = [s for s, _p in conn.cursors[0].executed]
    assert sqls[0] == "SELECT ctx.begin_task(%s)"
    assert sqls[1] == "SELECT 1"
    assert sqls[2] == "SELECT name, security FROM api.kind_security(%s)"
    assert sqls.count("SELECT name, security FROM api.kind_security(%s)") == 1
    # First event (security) has no SAVEPOINT; second (non-security) uses SAVEPOINT sw_ev.
    assert sqls[3].startswith("SELECT api.event_append(")
    assert sqls[4] == "SAVEPOINT sw_ev"
    assert sqls[5].startswith("SELECT api.event_append(")
    assert sqls[6] == "RELEASE SAVEPOINT sw_ev"
    assert conn.committed == 1
    assert spooled == []

    # 3. Security event with state change: lock_timeout (55P03) rolls back whole tx -> StoreUnavailable, NO spool.
    def sec_timeout_handler(sql_text: str, params: Any):
        if "ctx.begin_task" in sql_text:
            return [(True,)]
        if "api.kind_security" in sql_text:
            return [("auth.login", True)]
        if "api.event_append" in sql_text:
            raise _FakePgError("canceling statement due to lock timeout", sqlstate="55P03")
        return []

    conn_sec = _FakeConn(sec_timeout_handler)
    wh_sec = WriteHandle(_FakeConnector(conn_sec), process="service")
    with pytest.raises(StoreUnavailable):
        with wh_sec.task("signin") as tx:
            tx.event("auth.login", {"type": "hub", "id": "", "name": ""}, {"type": "user", "id": "u", "name": "a"})
    assert conn_sec.committed == 0
    assert conn_sec.rolled_back == 1
    assert spooled == []

    # 4. Non-security event with state change: SAVEPOINT rollback + audit_spool.spool_event + COMMIT state change.
    def nonsec_timeout_handler(sql_text: str, params: Any):
        if "ctx.begin_task" in sql_text:
            return [(True,)]
        if "api.kind_security" in sql_text:
            return [("spool.moved", False)]
        if "api.event_append" in sql_text:
            raise _FakePgError("lock timeout", sqlstate="55P03")
        return []

    conn_nonsec = _FakeConn(nonsec_timeout_handler)
    wh_nonsec = WriteHandle(_FakeConnector(conn_nonsec), process="helper")
    with wh_nonsec.helper() as tx:
        tx.event("spool.moved", {"type": "spool", "id": "1", "name": "s"}, {"type": "user", "id": "u", "name": "a"})
    sqls_ns = [s for s, _p in conn_nonsec.cursors[0].executed]
    assert "SAVEPOINT sw_ev" in sqls_ns
    assert "ROLLBACK TO SAVEPOINT sw_ev" in sqls_ns
    assert conn_nonsec.committed == 1
    assert len(spooled) == 1
    assert spooled[0]["kind"] == "spool.moved"
    assert spooled[0]["source"] == "root"

    # 5. Standalone security event (has_state_change=False): failure spools instead of losing event.
    spooled.clear()
    conn_standalone = _FakeConn(sec_timeout_handler)
    wh_standalone = WriteHandle(_FakeConnector(conn_standalone), process="service")
    sid = uuid4()
    with wh_standalone.task("signin") as tx:
        tx.event(
            "auth.login",
            {"type": "hub", "id": "", "name": ""},
            {"type": "user", "id": "u", "name": "a"},
            spool_id=sid,
            has_state_change=False,
        )
    assert len(spooled) == 1
    assert spooled[0]["spool_id"] == sid
    assert spooled[0]["source"] == "service"

    # 6. Unknown kind fails before commit with ConstraintViolation and never spools.
    spooled.clear()

    def unknown_handler(sql_text: str, params: Any):
        if "ctx.begin_task" in sql_text:
            return [(True,)]
        if "api.kind_security" in sql_text:
            return []
        return []

    conn_unk = _FakeConn(unknown_handler)
    wh_unk = WriteHandle(_FakeConnector(conn_unk), process="service")
    with pytest.raises(ConstraintViolation):
        with wh_unk.task("signin") as tx:
            tx.event("bogus.unknown", {"type": "hub", "id": "", "name": ""}, {"type": "hub", "id": "", "name": ""})
    assert conn_unk.committed == 0
    assert conn_unk.rolled_back == 1
    assert spooled == []


# ---------------------------------------------------------------------------
# 6. Live PostgreSQL integration tests (Linux / sw_pg fixtures)
# ---------------------------------------------------------------------------


def test_live_read_only_roles_connect_to_primary(pg_cluster, pg_db, monkeypatch) -> None:
    """Use the fixture transport to test the remote session selector against real role defaults."""
    from spoolwarden.enterprise.store import server_ca
    monkeypatch.setattr(server_ca, "require", lambda: "/etc/ca-copy.pem")    # no CA here
    psycopg, _ = pool._import_psycopg()
    cfg = conninfo.parse_database_xml(
        '<enterprise-database version="1">'
        '  <server mode="remote" host="pg.example" hostaddr="10.20.0.15" port="5432" '
        '          dbname="sw" sslmode="verify-full" sslrootcert="/etc/ca.pem" auth="cert"/>'
        "</enterprise-database>"
    )
    for role in ("service_r", "web_r", "helper_r", "backup"):
        params = conninfo.build_conninfo_params(cfg, role)
        dsn = pg_cluster.conninfo(dbname=pg_db, user=params["user"])
        with psycopg.connect(dsn, target_session_attrs=params["target_session_attrs"]) as conn:
            assert conn.execute("SHOW default_transaction_read_only").fetchone() == ("on",)
            assert conn.execute("SELECT pg_is_in_recovery()").fetchone() == (False,)
        with pytest.raises(psycopg.OperationalError):
            with psycopg.connect(dsn, target_session_attrs="read-write"):
                pytest.fail(f"{role} unexpectedly opened a writable session")


def test_live_store_open_handles_and_health(pg_db, pg_role_conn) -> None:
    store_pkg.reset_for_tests()
    try:
        owner_conn = pg_role_conn("sw_owner")
        with owner_conn.cursor() as ocur:
            ocur.execute("SELECT count(*) FROM policy.document")
            if ocur.fetchone()[0] == 0:
                doc = '<enterprise version="1"/>'
                ocur.execute(
                    "INSERT INTO policy.document ("
                    "  actor_type, document, document_sha256, toggles_on, "
                    "  browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
                    "  sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, audit_keep_days"
                    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        "installer",
                        doc,
                        hashlib.sha256(doc.encode("utf-8")).digest(),
                        [],
                        1800,
                        28800,
                        86400,
                        604800,
                        86400,
                        604800,
                        10,
                        400,
                    ),
                )
                owner_conn.commit()

        svc = store_pkg.get("service")
        web = store_pkg.get("web")
        hlp = store_pkg.get("helper")

        assert isinstance(svc, Store)
        assert svc.write is not None
        assert web.write is None
        assert hlp.write is not None

        h = svc.health()
        assert h["connected"] is True
        assert h["pg_major"] is not None and h["pg_major"] >= 16
        assert h["schema_version"] is not None and h["schema_version"] >= 4

        pp = svc.read.public_policy()
        assert isinstance(pp, types.PublicPolicyRow)
        assert pp.version >= 1

        with hlp.read.helper() as tx:
            tx.cur.execute("SELECT ctx.task()")
            assert tx.cur.fetchone()[0] == "maintenance"

        with hlp.write.helper() as tx:
            tx.cur.execute("SELECT ctx.task()")
            assert tx.cur.fetchone()[0] == "maintenance"

        with pytest.raises(PermissionDenied):
            with svc.write.user(b"\x11" * 32):
                pass
    finally:
        store_pkg.reset_for_tests()


def test_live_restore_pending_blocks_store_open(pg_db, pg_role_conn) -> None:
    store_pkg.reset_for_tests()
    try:
        # 1. File marker blocks open_store immediately.
        marker = conninfo.restore_pending_path()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('<restore-pending restore_id="rst_file" step="started"/>', encoding="utf-8")
        try:
            with pytest.raises(RestorePendingError):
                store_pkg.get("service")
        finally:
            marker.unlink(missing_ok=True)

        # 2. restore_state.restore_pending row blocks open_store for service, web, and helper.
        owner_conn = pg_role_conn("sw_owner")
        with owner_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO restore_state.restore_pending (restore_id, step, dump_sha256) "
                "VALUES (%s, %s, %s)",
                ("rst_db", "schema", b"\x00" * 32),
            )
        owner_conn.commit()

        with pytest.raises(RestorePendingError):
            store_pkg.get("service")
        with pytest.raises(RestorePendingError):
            store_pkg.get("web")

        hlp = store_pkg.get("helper")
        with pytest.raises(RestorePendingError):
            with hlp.read.helper():
                pass
    finally:
        store_pkg.reset_for_tests()


def test_live_tx_event_queue_and_lock_timeout_rules(
    pg_db,
    pg_role_conn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_pkg.reset_for_tests()
    spooled: list[dict[str, Any]] = []
    fake_spool = pytypes.ModuleType("spoolwarden.enterprise.store.audit_spool")

    def _record_spool(**kwargs):
        spooled.append(kwargs)
        return kwargs.get("spool_id") or uuid4()

    fake_spool.spool_event = _record_spool  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "spoolwarden.enterprise.store.audit_spool", fake_spool)
    monkeypatch.setattr(store_pkg, "audit_spool", fake_spool, raising=False)

    try:
        svc = store_pkg.get("service")
        assert svc.write is not None

        # 1. Normal commit appends both security and non-security events in order.
        with svc.write.task("maintenance") as tx:
            tx.cur.execute("SELECT api.note_set(%s, %s)", ("forwarded_loopback", "v1"))
            tx.event(
                "settings.changed",
                {"type": "hub", "id": "hub", "name": "Hub"},
                {"type": "hub", "id": "", "name": "Hub"},
                data={"group": "test"},
            )
            tx.event(
                "spool.low",
                {"type": "spool", "id": "9", "name": "PLA"},
                {"type": "hub", "id": "", "name": "Hub"},
                condition=("spool-low:9", "raised"),
            )

        # 2. Hold lock on audit.chain_head so api.event_append hits lock_timeout (55P03).
        blocker = pg_role_conn("sw_owner")
        with blocker.cursor() as bcur:
            bcur.execute("SELECT last_id FROM audit.chain_head FOR UPDATE")
            bcur.fetchone()

        try:
            # Security event with state change rolls back whole tx -> StoreUnavailable.
            with pytest.raises(StoreUnavailable):
                with svc.write.task("maintenance") as tx:
                    tx.cur.execute("SET LOCAL lock_timeout = '100ms'")
                    tx.cur.execute("SELECT api.note_set(%s, %s)", ("forwarded_loopback", "should_rollback"))
                    tx.event(
                        "settings.changed",
                        {"type": "hub", "id": "hub", "name": "Hub"},
                        {"type": "hub", "id": "", "name": "Hub"},
                    )
            assert spooled == []
            # the security rollback rolled back the note too (the service may set only its own note names)
            with blocker.cursor() as ccur:
                ccur.execute("SELECT value FROM ops.note WHERE name = 'forwarded_loopback'")
                assert ccur.fetchone()[0] == "v1"

            # Non-security event with state change rolls back savepoint, spools, and commits state change.
            with svc.write.task("maintenance") as tx:
                tx.cur.execute("SET LOCAL lock_timeout = '100ms'")
                tx.cur.execute("SELECT api.note_set(%s, %s)", ("forwarded_loopback", "committed"))
                tx.event(
                    "spool.moved",
                    {"type": "spool", "id": "9", "name": "PLA"},
                    {"type": "hub", "id": "", "name": "Hub"},
                )
            assert len(spooled) == 1
            assert spooled[0]["kind"] == "spool.moved"
        finally:
            blocker.rollback()

        # Verify security rollback rolled back ops.note, while non-security committed ops.note.
        check_conn = pg_role_conn("sw_owner")
        with check_conn.cursor() as ccur:
            ccur.execute(
                "SELECT name, value FROM ops.note WHERE name = %s",
                ("forwarded_loopback",),
            )
            found = dict(ccur.fetchall())
        assert found.get("forwarded_loopback") == "committed"
    finally:
        store_pkg.reset_for_tests()


def test_required_schema_version_fails_closed_on_missing_or_malformed(tmp_path: Path) -> None:
    missing = tmp_path / "missing.xml"
    with pytest.raises(SchemaIncompatibleError, match="missing or invalid"):
        pool._required_schema_version(missing)

    malformed = tmp_path / "malformed.xml"
    malformed.write_text("<schema version='1'", encoding="utf-8")
    with pytest.raises(SchemaIncompatibleError, match="missing or invalid"):
        pool._required_schema_version(malformed)

    bad_attr = tmp_path / "bad_attr.xml"
    bad_attr.write_text("<schema version='notanint' compatible_from='1'/>", encoding="utf-8")
    with pytest.raises(SchemaIncompatibleError, match="missing or invalid"):
        pool._required_schema_version(bad_attr)

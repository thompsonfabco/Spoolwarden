"""Tests for transactional PostgreSQL migrations, expand/contract lint, older-release rules, and updater rollback guard."""
from __future__ import annotations

import base64
import hashlib
import io
import secrets
import shutil
import time
import tarfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from fakes.hub_settings import hub_modules
from spoolwarden import config, modules, release, update_preflight, updates
from spoolwarden.enterprise.store import errors as store_errors, migrate

_LATEST = migrate.schema_requirement()[0]  # version of the newest bundled migration
_NEXT = _LATEST + 1  # version the fake newer-release migrations in these tests take


def _make_release_tarball(
    version: str,
    *,
    schema_xml: bytes | None = None,
    mode: str = "wheel",
) -> bytes:
    """Build a release tarball carrying install.sh and optionally schema.xml (in a wheel or direct file)."""
    top = f"spoolwarden-{version}"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        install_bytes = b"#!/bin/bash\nexit 0\n"
        info = tarfile.TarInfo(f"{top}/install.sh")
        info.size = len(install_bytes)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(install_bytes))

        if schema_xml is not None:
            if mode == "wheel":
                whl_buf = io.BytesIO()
                with zipfile.ZipFile(whl_buf, "w") as zf:
                    zf.writestr("filament_kit/enterprise/store/schema.xml", schema_xml)
                whl_bytes = whl_buf.getvalue()
                winfo = tarfile.TarInfo(f"{top}/filament_kit-{version}-py3-none-any.whl")
                winfo.size = len(whl_bytes)
                winfo.mode = 0o644
                tf.addfile(winfo, io.BytesIO(whl_bytes))
            elif mode == "direct":
                sinfo = tarfile.TarInfo(f"{top}/schema.xml")
                sinfo.size = len(schema_xml)
                sinfo.mode = 0o644
                tf.addfile(sinfo, io.BytesIO(schema_xml))
    return buf.getvalue()


def _write_kept_release(
    releases_dir: Path,
    priv_key: ed25519.Ed25519PrivateKey,
    version: str,
    *,
    schema_xml: bytes | None = None,
    mode: str = "wheel",
) -> Path:
    """Write a signed, verified kept release under `<releases_dir>/<version>/`."""
    tar_bytes = _make_release_tarball(version, schema_xml=schema_xml, mode=mode)
    tar_name = f"spoolwarden-{version}.tar.gz"
    sums = f"{hashlib.sha256(tar_bytes).hexdigest()}  {tar_name}\n".encode("ascii")
    sig = base64.b64encode(priv_key.sign(sums)) + b"\n"
    folder = releases_dir / version
    folder.mkdir(parents=True, exist_ok=True)
    (folder / tar_name).write_bytes(tar_bytes)
    (folder / release.SUMS).write_bytes(sums)
    (folder / release.SIG).write_bytes(sig)
    return folder


@pytest.fixture
def release_env(tmp_path, monkeypatch):
    """Isolated etc/state/opt/backups with a fresh Ed25519 release signing key."""
    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    priv = ed25519.Ed25519PrivateKey.generate()
    raw_pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setattr(release, "PUBKEY", base64.b64encode(raw_pub).decode("ascii"))
    monkeypatch.setattr(updates, "current_version", lambda: "1.1.0")
    return tmp_path, priv


def _save_cfg(on: tuple[str, ...]) -> dict:
    cfg = config.load()
    modules.native_settings(cfg)      # the settings a 0.8.0 Hub has: the built-in inventory
    cfg["modules"] = hub_modules(on)
    config.save(cfg)
    return config.load()


@contextmanager
def _fresh_owner_db(pg_cluster):
    """Create a fresh empty database owned by `sw_owner`, yield `(db_name, owner_conn)`, then drop it."""
    import psycopg
    from psycopg import sql

    db_name = f"t_mig_{secrets.token_hex(6)}"
    with psycopg.connect(
        host=pg_cluster.connect_host,
        port=pg_cluster.port,
        dbname="postgres",
        user="postgres",
        autocommit=True,
    ) as admin:
        admin.execute(
            sql.SQL(
                "CREATE DATABASE {} OWNER sw_owner ENCODING 'UTF8' "
                "LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0"
            ).format(sql.Identifier(db_name))
        )
        admin.execute(sql.SQL("ALTER DATABASE {} SET timezone = 'UTC'").format(sql.Identifier(db_name)))
        admin.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(db_name)))
        admin.execute(
            sql.SQL(
                "GRANT CONNECT ON DATABASE {} TO sw_service_r, sw_service_w, sw_web_r, "
                "sw_helper_r, sw_helper_w, sw_backup, sw_inventory_r, sw_inventory_w"
            ).format(sql.Identifier(db_name))
        )
    # the catalogue grants bootstrap.sql gives the spoolwarden database (the RLS gate refuses a database without them)
    from spoolwarden.enterprise.store import remote

    with psycopg.connect(
        host=pg_cluster.connect_host,
        port=pg_cluster.port,
        dbname=db_name,
        user="postgres",
        autocommit=True,
    ) as admin:
        admin.execute("\n".join(remote.render_catalog_acl(remote.DEFAULT_ROLES)))
    try:
        with psycopg.connect(
            host=pg_cluster.connect_host,
            port=pg_cluster.port,
            dbname=db_name,
            user="sw_owner",
        ) as owner_conn:
            yield db_name, owner_conn
    finally:
        with psycopg.connect(
            host=pg_cluster.connect_host,
            port=pg_cluster.port,
            dbname="postgres",
            user="postgres",
            autocommit=True,
        ) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_catalog.pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))


# ---------------------------------------------------------------- schema.xml & compatibility (pure Python)


def test_schema_xml_requirement_and_parser():
    assert migrate.schema_requirement() == (81, 4)
    assert migrate.parse_schema_xml(b'<schema version="5" compatible_from="4"/>') == (5, 4)

    for bad in (
        b"<other version='4' compatible_from='4'/>",
        b"<schema version='4'/>",
        b"<schema version='0' compatible_from='0'/>",
        b"<schema version='4' compatible_from='5'/>",
        b"<schema version='abc' compatible_from='4'/>",
        b"<!DOCTYPE x [<!ENTITY a 'boom'>]><schema version='4' compatible_from='4'/>",
    ):
        with pytest.raises(ValueError):
            migrate.parse_schema_xml(bad)


def test_check_compatibility_matrix():
    current, oldest = migrate.schema_requirement()
    migrate.check_compatibility(current, oldest)
    migrate.check_compatibility(current, current)
    migrate.check_compatibility(current + 1, oldest)
    with pytest.raises(store_errors.SchemaIncompatibleError, match="older than this Hub requires"):
        migrate.check_compatibility(current - 1, oldest)
    with pytest.raises(store_errors.SchemaIncompatibleError, match="newer than this Hub supports"):
        migrate.check_compatibility(current + 1, current + 1)
    with pytest.raises(store_errors.SchemaIncompatibleError):
        migrate.check_compatibility(0, 0)
    with pytest.raises(store_errors.SchemaIncompatibleError):
        migrate.check_compatibility(4, 5)


# ---------------------------------------------------------------- expand / contract & transactional DDL lint


def test_checked_in_migrations_pass_expand_contract_and_tx_lint():
    migrations = migrate.discover_migrations()
    req_version, _ = migrate.schema_requirement()
    assert len(migrations) == req_version
    assert [m.version for m in migrations] == list(range(1, req_version + 1))
    assert migrate.lint_migrations(migrations) == []


@pytest.mark.parametrize(
    "bad_sql",
    [
        "CREATE INDEX CONCURRENTLY foo_ix ON ops.note (at);",
        "CREATE UNIQUE INDEX CONCURRENTLY foo_uq ON ops.note (name);",
        "DROP INDEX CONCURRENTLY foo_ix;",
        "REINDEX TABLE CONCURRENTLY ops.note;",
        "ALTER TABLE audit.event DETACH PARTITION audit.event_y2026m01 CONCURRENTLY;",
        "VACUUM ops.note;",
        "ALTER SYSTEM SET work_mem = '8MB';",
        "CREATE DATABASE extra;",
        "DROP DATABASE extra;",
        "BEGIN; SELECT 1; COMMIT;",
    ],
)
def test_lint_forbids_non_transactional_ddl(bad_sql):
    for kind in ("expand", "contract"):
        errs = migrate.lint_migration_sql(bad_sql, version=5, kind=kind, filename="0005_bad.sql")
        assert errs, f"expected non-transactional lint error for {bad_sql!r} ({kind})"


def test_lint_allows_plpgsql_begin_end_inside_dollar_quotes():
    good_sql = """
    -- kind: expand
    -- release: 1.0.0
    CREATE FUNCTION ops.dummy_fn() RETURNS integer LANGUAGE plpgsql AS $$
    BEGIN
      -- DROP TABLE inside comment in body
      RETURN 1;
    END $$;
    """
    assert migrate.lint_migration_sql(good_sql, version=5, kind="expand", filename="0005_fn.sql") == []


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DROP TABLE ops.note;",
        "DROP SCHEMA identity;",
        "DROP SCHEMA IF EXISTS public;",
        "ALTER TABLE ops.note DROP COLUMN value;",
        "ALTER TABLE ops.note DROP value;",
        "DROP INDEX event_id_ix;",
        "ALTER TABLE ops.note DROP CONSTRAINT note_pk;",
        "DROP FUNCTION ops.new_id(text);",
        "DROP VIEW v_self.policy;",
        "DROP TRIGGER t ON ops.note;",
        "DROP TYPE my_enum;",
        "ALTER TABLE ops.note RENAME TO note_old;",
        "ALTER TABLE ops.note RENAME COLUMN value TO val;",
        "ALTER TABLE ops.note ALTER COLUMN value TYPE integer;",
        "ALTER TABLE ops.note ALTER COLUMN value SET DATA TYPE integer;",
        "ALTER TABLE ops.note ALTER COLUMN value SET NOT NULL;",
        "ALTER TABLE ops.note ADD COLUMN extra text NOT NULL;",
    ],
)
def test_lint_forbids_destructive_ddl_in_expand(bad_sql):
    errs = migrate.lint_migration_sql(bad_sql, version=5, kind="expand", filename="0005_bad.sql")
    assert errs, f"expected expand lint error for {bad_sql!r}"


def test_lint_allows_safe_expand_and_contract_ddl():
    # Migration 0001 may drop the default public schema.
    assert migrate.lint_migration_sql("DROP SCHEMA IF EXISTS public;", version=1, kind="expand", filename="0001_base.sql") == []
    # Safe additive changes in expand.
    safe_expand = """
    CREATE TABLE ops.extra (id text PRIMARY KEY NOT NULL);
    ALTER TABLE ops.note ADD COLUMN tag text;
    ALTER TABLE ops.note ADD COLUMN flag boolean NOT NULL DEFAULT false;
    ALTER TABLE ops.note ADD COLUMN tag_lower text GENERATED ALWAYS AS (lower(tag)) STORED NOT NULL;
    ALTER TABLE ops.note ALTER COLUMN value DROP NOT NULL;
    """
    assert migrate.lint_migration_sql(safe_expand, version=5, kind="expand", filename="0005_ok.sql") == []
    # Contract migrations may drop and narrow.
    safe_contract = """
    ALTER TABLE ops.note DROP COLUMN tag;
    ALTER TABLE ops.note ALTER COLUMN value SET NOT NULL;
    DROP TABLE ops.extra;
    """
    assert migrate.lint_migration_sql(safe_contract, version=6, kind="contract", filename="0006_clean.sql") == []


def test_lint_forbids_same_release_expand_and_contract(tmp_path):
    m1 = tmp_path / "0001_add.sql"
    m2 = tmp_path / "0002_drop.sql"
    m1.write_text("-- kind: expand\n-- release: 1.2.0\nALTER TABLE ops.note ADD COLUMN old_col text;\n", encoding="utf-8")
    m2.write_text("-- kind: contract\n-- release: 1.2.0\nALTER TABLE ops.note DROP COLUMN old_col;\n", encoding="utf-8")
    errs = migrate.lint_migrations(migrate.discover_migrations(tmp_path))
    assert any("same release" in e for e in errs)

    # Contracting one release later is permitted.
    m2.write_text("-- kind: contract\n-- release: 1.3.0\nALTER TABLE ops.note DROP COLUMN old_col;\n", encoding="utf-8")
    assert migrate.lint_migrations(migrate.discover_migrations(tmp_path)) == []


# ---------------------------------------------------------------- updates._schema_fits (pure Python)


def test_updates_schema_fits_untouched_when_enterprise_off(release_env, monkeypatch):
    tmp_path, priv = release_env
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(tmp_path / "state" / "inventory.db"))
    (tmp_path / "state" / "inventory.db").touch()       # the store of the 0.8.0 Hub this rolls back (`_save_cfg` names it)
    monkeypatch.setattr(update_preflight, "require_backup", lambda cfg, target: None)  # the schema check is tested here; the backup evidence has its own tests (test_backup_assurance.py)
    cfg = _save_cfg(("server", "updates"))
    _write_kept_release(updates.store(), priv, "1.0.0", schema_xml=None)
    updates._write_state(previous="1.0.0")

    def boom():
        raise AssertionError("read_schema_state must not be called when Enterprise is OFF")

    monkeypatch.setattr(migrate, "read_schema_state", boom)
    assert updates._schema_fits("1.0.0") is True
    assert updates.job_refusal("rollback", verified="1.0.0") is None
    ran = []
    assert updates.rollback(cfg, run=lambda cmd: ran.append(cmd) or 0) == 0
    assert any(c[0] == "bash" for c in ran)


def test_updates_schema_fits_wheel_direct_missing_and_incompatible(release_env, monkeypatch, capsys):
    tmp_path, priv = release_env
    cfg = _save_cfg(("spoolman", "server", "updates", "enterprise"))

    # Release 1.0.0 ships schema.xml (4, 4) inside its wheel; 1.0.1 ships it directly; 1.0.2 has none.
    _write_kept_release(updates.store(), priv, "1.0.0", schema_xml=b'<schema version="4" compatible_from="4"/>', mode="wheel")
    _write_kept_release(updates.store(), priv, "1.0.1", schema_xml=b'<schema version="4" compatible_from="4"/>', mode="direct")
    _write_kept_release(updates.store(), priv, "1.0.2", schema_xml=None)
    _write_kept_release(updates.store(), priv, "1.2.0", schema_xml=b'<schema version="5" compatible_from="4"/>', mode="wheel")

    # 1) DB at (4, 4) -> v4 fits (wheel and direct), v5 forward upgrade fits, missing schema.xml refused.
    monkeypatch.setattr(migrate, "read_schema_state", lambda: (4, 4))
    assert updates._schema_fits("1.0.0") is True
    assert updates._schema_fits("1.0.1") is True
    assert updates._schema_fits("1.2.0") is True
    assert updates._schema_fits("1.0.2") is False
    assert "no Enterprise database schema version" in capsys.readouterr().err

    # 2) DB at (5, 4) (expand migration only) -> rollback to v4 still fits!
    monkeypatch.setattr(migrate, "read_schema_state", lambda: (5, 4))
    updates._write_state(previous="1.0.0")
    assert updates._schema_fits("1.0.0") is True
    assert updates.job_refusal("rollback", verified="1.0.0") is None

    # 3) DB at (5, 5) (contract migration raised compatible_from) -> rollback to v4 refused before install.sh!
    monkeypatch.setattr(migrate, "read_schema_state", lambda: (5, 5))
    assert updates._schema_fits("1.0.0") is False
    err = capsys.readouterr().err
    assert "requires schema 4" in err and "compatible from 5" in err
    refusal = updates.job_refusal("rollback", verified="1.0.0")
    assert refusal is not None and "requires schema 4" in refusal
    ran = []
    assert updates.rollback(cfg, run=lambda cmd: ran.append(cmd) or 0) == 1
    assert ran == []

    # 4) DB unreachable -> fail closed.
    def unavailable():
        raise store_errors.StoreUnavailable("connection refused")

    monkeypatch.setattr(migrate, "read_schema_state", unavailable)
    assert updates._schema_fits("1.0.0") is False
    assert "cannot check the Enterprise database schema" in capsys.readouterr().err

    # 5) DB not yet initialized (read_schema_state returns None) -> allowed.
    monkeypatch.setattr(migrate, "read_schema_state", lambda: None)
    assert updates._schema_fits("1.0.0") is True


# ---------------------------------------------------------------- live PostgreSQL migration tests


def test_pg_run_migrations_fresh_db_and_idempotent(pg_cluster, pg_template_db):
    with _fresh_owner_db(pg_cluster) as (_db_name, owner_conn):
        ver = migrate.run_migrations(owner_conn, pre_dump=False)
        assert ver == _LATEST

        with owner_conn.cursor() as cur:
            cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
            assert cur.fetchone() == (_LATEST, 4)

            cur.execute("SELECT version, name, kind, sha256 FROM ops.schema_migration ORDER BY version")
            rows = cur.fetchall()
            local = migrate.discover_migrations()
            assert [r[0] for r in rows] == [m.version for m in local]
            assert [bytes(r[3]) for r in rows] == [m.sha256 for m in local]

            cur.execute("SELECT ikey, okey FROM ctx.key WHERE singleton = true")
            key_row = cur.fetchone()
            assert key_row is not None
            ikey1, okey1 = bytes(key_row[0]), bytes(key_row[1])
            assert len(ikey1) == 64 and len(okey1) == 64

            cur.execute("SELECT process, role FROM ops.process_role ORDER BY process")
            proc_map = dict(cur.fetchall())
            for proc in migrate.PROCESS_ROLE_KEYS:
                assert proc_map[proc] == migrate.DEFAULT_ROLES[proc]

            # No definer retains CREATE on any schema after commit.
            for schema, definers in migrate._DEFINER_SCHEMAS:
                for key in definers:
                    cur.execute(
                        "SELECT has_schema_privilege(%s, %s, 'CREATE')",
                        (migrate.DEFAULT_ROLES[key], schema),
                    )
                    assert cur.fetchone()[0] is False, f"{key} kept CREATE on {schema}"

            # PUBLIC has no EXECUTE on any function in product schemas.
            cur.execute(
                "SELECT n.nspname, p.proname "
                "FROM pg_catalog.pg_proc p "
                "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname IN ('ctx', 'api', 'auth', 'audit', 'policy', 'ops') "
                "  AND has_function_privilege('public', p.oid, 'EXECUTE')"
            )
            assert cur.fetchall() == []

        # Idempotent re-run keeps ctx.key untouched and returns the latest version.
        assert migrate.run_migrations(owner_conn, pre_dump=False) == _LATEST
        with owner_conn.cursor() as cur:
            cur.execute("SELECT ikey, okey FROM ctx.key WHERE singleton = true")
            ikey2, okey2 = cur.fetchone()
            assert bytes(ikey2) == ikey1 and bytes(okey2) == okey1


def test_pg_x0039_migration_preserves_attributable_grants_and_disarms_ambiguous_pools(pg_cluster, pg_template_db):
    with _fresh_owner_db(pg_cluster) as (_db_name, db):
        assert migrate.run_migrations(db, to_version=37, render=False, pre_dump=False) == 37
        with db.cursor() as cur:
            for printer, owner, pool in (
                ("x0039-verified", "first-owner", "verified-pool"),
                ("x0039-ambiguous-1", "first-owner", "ambiguous-pool"),
                ("x0039-ambiguous-2", "second-owner", "ambiguous-pool"),
            ):
                cur.execute(
                    "INSERT INTO production.printer_profile(printer_id,owner_id,project_id,pool_id,registry_generation,revision) "
                    "VALUES(%s,%s,'',%s,1,1)", (printer, owner, pool),
                )
            grants = {}
            for pool in ("verified-pool", "ambiguous-pool"):
                cur.execute(
                    "INSERT INTO production.automation_grant(owner_id,scope_kind,scope_id,pool_id,allowed_actions,"
                    "armed_by,arm_generation,policy_revision,window_start,window_end) "
                    "VALUES('first-owner','pool',%s,%s,ARRAY['stage'],'first-owner',2,1,now(),now()+interval '1 hour') "
                    "RETURNING grant_id", (pool, pool),
                )
                grants[pool] = cur.fetchone()[0]
                cur.execute(
                    "INSERT INTO production.automation_latch(scope_kind,scope_id,owner_id,pool_id,armed,latch_generation,active_grant_id) "
                    "VALUES('pool',%s,'first-owner',%s,true,2,%s)", (pool, pool, grants[pool]),
                )
        db.commit()

        assert migrate.run_migrations(db, to_version=38, pre_dump=False) == 38
        with db.cursor() as cur:
            cur.execute(
                "SELECT pool_id,armed,latch_generation,active_grant_id FROM production.automation_latch ORDER BY pool_id"
            )
            assert cur.fetchall() == [
                ("ambiguous-pool", False, 3, None),
                ("verified-pool", True, 2, grants["verified-pool"]),
            ]
            cur.execute(
                "SELECT pool_id,revoked_at IS NOT NULL FROM production.automation_grant ORDER BY pool_id"
            )
            assert cur.fetchall() == [("ambiguous-pool", True), ("verified-pool", False)]
            cur.execute("SELECT compatible_from FROM ops.schema_state WHERE singleton")
            assert cur.fetchone() == (4,)


def test_pg_run_migrations_to_version_and_no_render(pg_cluster, pg_template_db):
    with _fresh_owner_db(pg_cluster) as (_db_name, owner_conn):
        ver = migrate.run_migrations(owner_conn, to_version=2, render=False, pre_dump=False)
        assert ver == 2

        with owner_conn.cursor() as cur:
            cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
            assert cur.fetchone() == (2, 2)
            cur.execute("SELECT version FROM ops.schema_migration ORDER BY version")
            assert [r[0] for r in cur.fetchall()] == [1, 2]
            cur.execute("SELECT 1 FROM ctx.key WHERE singleton = true")
            assert cur.fetchone() is not None
            # RLS is not forced yet when render=False.
            cur.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_catalog.pg_class "
                "WHERE oid = 'identity.app_user'::regclass"
            )
            assert cur.fetchone() == (False, False)

        # Finish migrating to the latest version with render=True.
        assert migrate.run_migrations(owner_conn, render=True, pre_dump=False) == _LATEST
        with owner_conn.cursor() as cur:
            cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
            assert cur.fetchone() == (_LATEST, 4)
            cur.execute("SELECT version FROM ops.schema_migration ORDER BY version")
            assert [r[0] for r in cur.fetchall()] == list(range(1, _LATEST + 1))
            cur.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_catalog.pg_class "
                "WHERE oid = 'identity.app_user'::regclass"
            )
            assert cur.fetchone() == (True, True)


def test_pg_pre_dump_called_only_when_pending_on_existing_db(pg_db, pg_role_conn, tmp_path, monkeypatch):
    from spoolwarden.enterprise.store import restore

    migs_dir = tmp_path / "migrations"
    shutil.copytree(migrate.MIGRATIONS_DIR, migs_dir)
    (migs_dir / f"{_NEXT:04d}_extra_task.sql").write_text(
        "-- kind: expand\n-- release: 1.1.0\nINSERT INTO ops.task VALUES ('extra_maint') ON CONFLICT DO NOTHING;\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", migs_dir)
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))

    dumped: list[Path] = []

    def fake_dump(out_path: Path, *, conn=None):
        out_path.write_bytes(b"PGDMP-test")
        dumped.append(out_path)
        return None

    monkeypatch.setattr(restore, "dump_to_file", fake_dump)

    owner_conn = pg_role_conn("sw_owner")
    assert migrate.run_migrations(owner_conn, pre_dump=True) == _NEXT
    assert len(dumped) == 1
    assert dumped[0].name.startswith(f"pre-migrate-{_LATEST}-{_NEXT}-") and dumped[0].name.endswith(".dump")

    # Second run has nothing pending: no dump taken.
    assert migrate.run_migrations(owner_conn, pre_dump=True) == _NEXT
    assert len(dumped) == 1


def test_pg_sha256_tamper_refused(pg_db, pg_role_conn, tmp_path, monkeypatch):
    migs_dir = tmp_path / "migrations"
    shutil.copytree(migrate.MIGRATIONS_DIR, migs_dir)
    p1 = migs_dir / "0001_base.sql"
    p1.write_text(p1.read_text(encoding="utf-8") + "\n-- tampered\n", encoding="utf-8")
    (migs_dir / f"{_NEXT:04d}_should_not_run.sql").write_text(
        "-- kind: expand\n-- release: 1.1.0\nINSERT INTO ops.task VALUES ('tamper_test');\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", migs_dir)

    owner_conn = pg_role_conn("sw_owner")
    with pytest.raises(store_errors.StoreError, match="SHA-256 mismatch"):
        migrate.run_migrations(owner_conn, pre_dump=False)

    with owner_conn.cursor() as cur:
        cur.execute("SELECT version FROM ops.schema_state WHERE singleton = true")
        assert cur.fetchone() == (_LATEST,)
        cur.execute("SELECT 1 FROM ops.task WHERE name = 'tamper_test'")
        assert cur.fetchone() is None


def test_pg_failed_migration_rolls_back_atomically(pg_db, pg_role_conn, tmp_path, monkeypatch):
    migs_dir = tmp_path / "migrations"
    shutil.copytree(migrate.MIGRATIONS_DIR, migs_dir)
    (migs_dir / f"{_NEXT:04d}_boom.sql").write_text(
        "-- kind: expand\n-- release: 1.1.0\n"
        "CREATE TABLE ops.should_roll_back (id integer PRIMARY KEY);\n"
        "SELECT 1 / 0;\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", migs_dir)

    owner_conn = pg_role_conn("sw_owner")
    with pytest.raises(Exception):
        migrate.run_migrations(owner_conn, pre_dump=False)

    with owner_conn.cursor() as cur:
        cur.execute("SELECT to_regclass('ops.should_roll_back')")
        assert cur.fetchone() == (None,)
        cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
        assert cur.fetchone() == (_LATEST, _LATEST)


def test_pg_rls_gate_refuses_unmanaged_table_and_rolls_back(pg_db, pg_role_conn, tmp_path, monkeypatch):
    migs_dir = tmp_path / "migrations"
    shutil.copytree(migrate.MIGRATIONS_DIR, migs_dir)
    (migs_dir / f"{_NEXT:04d}_unmanaged.sql").write_text(
        "-- kind: expand\n-- release: 1.1.0\n"
        "CREATE TABLE ops.unmanaged_no_rls (id integer PRIMARY KEY);\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", migs_dir)

    owner_conn = pg_role_conn("sw_owner")
    with pytest.raises(store_errors.RoleCheckError):
        migrate.run_migrations(owner_conn, render=True, pre_dump=False)

    with owner_conn.cursor() as cur:
        cur.execute("SELECT to_regclass('ops.unmanaged_no_rls')")
        assert cur.fetchone() == (None,)
        cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
        assert cur.fetchone() == (_LATEST, _LATEST)


def test_pg_older_release_over_newer_compatible_schema_is_additive(pg_db, pg_role_conn, monkeypatch):
    from spoolwarden.enterprise.store import render as render_mod

    owner_conn = pg_role_conn("sw_owner")
    # Simulate a newer release (the next version, compatible_from 4) adding a table + grant to sw_service_r.
    with owner_conn.transaction():
        with owner_conn.cursor() as cur:
            cur.execute("CREATE TABLE ops.newer_release_item (id integer PRIMARY KEY)")
            cur.execute("ALTER TABLE ops.newer_release_item ENABLE ROW LEVEL SECURITY")
            cur.execute("ALTER TABLE ops.newer_release_item FORCE ROW LEVEL SECURITY")
            cur.execute(
                "CREATE POLICY newer_item_svc_r ON ops.newer_release_item FOR SELECT TO sw_service_r USING (true)"
            )
            cur.execute("GRANT SELECT ON ops.newer_release_item TO sw_service_r")
            cur.execute(
                "INSERT INTO ops.schema_migration (version, name, kind, sha256, release) "
                "VALUES (%s, 'newer_item', 'expand', %s, '1.1.0')",
                (_NEXT, hashlib.sha256(b"newer").digest()),
            )
            cur.execute(f"UPDATE ops.schema_state SET version = {_NEXT}, compatible_from = 4 WHERE singleton = true")
            # Revoke one v6 manifest grant to verify additive render restores what its own manifest grants.
            cur.execute("REVOKE SELECT ON ops.schema_state FROM sw_backup")

    seen_additive: list[bool] = []
    real_apply = render_mod.apply_manifest

    def spy_apply(conn, *, additive=False):
        seen_additive.append(additive)
        return real_apply(conn, additive=additive)

    monkeypatch.setattr(render_mod, "apply_manifest", spy_apply)

    ver = migrate.run_migrations(owner_conn, render=True, pre_dump=False)
    assert ver == _NEXT
    assert seen_additive == [True]

    with owner_conn.cursor() as cur:
        cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
        assert cur.fetchone() == (_NEXT, 4)
        # Newer release's table and grant were NOT dropped or revoked.
        cur.execute("SELECT to_regclass('ops.newer_release_item') IS NOT NULL")
        assert cur.fetchone() == (True,)
        cur.execute("SELECT has_table_privilege('sw_service_r', 'ops.newer_release_item', 'SELECT')")
        assert cur.fetchone() == (True,)
        # Older release's own manifest grant was restored additively.
        cur.execute("SELECT has_table_privilege('sw_backup', 'ops.schema_state', 'SELECT')")
        assert cur.fetchone() == (True,)


def test_pg_older_release_over_newer_incompatible_schema_refused(pg_db, pg_role_conn):
    owner_conn = pg_role_conn("sw_owner")
    with owner_conn.transaction():
        with owner_conn.cursor() as cur:
            cur.execute(f"UPDATE ops.schema_state SET version = {_NEXT}, compatible_from = {_NEXT} WHERE singleton = true")

    with pytest.raises(store_errors.SchemaIncompatibleError, match="newer than this Hub supports"):
        migrate.run_migrations(owner_conn, render=True, pre_dump=False)

    with owner_conn.cursor() as cur:
        cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
        assert cur.fetchone() == (_NEXT, _NEXT)


def test_pg_updates_schema_fits_reads_real_schema_state(pg_db, pg_role_conn, release_env, monkeypatch):
    _tmp_path, priv = release_env
    _save_cfg(("spoolman", "server", "updates", "enterprise"))
    _write_kept_release(updates.store(), priv, "1.0.0", schema_xml=f'<schema version="{_LATEST}" compatible_from="4"/>'.encode())
    updates._write_state(previous="1.0.0")

    owner_conn = pg_role_conn("sw_owner")
    real_read = migrate.read_schema_state
    monkeypatch.setattr(migrate, "read_schema_state", lambda conn=None: real_read(owner_conn))

    assert updates._schema_fits("1.0.0") is True

    with owner_conn.transaction():
        with owner_conn.cursor() as cur:
            cur.execute(f"UPDATE ops.schema_state SET version = {_NEXT}, compatible_from = 4 WHERE singleton = true")
    assert updates._schema_fits("1.0.0") is True

    with owner_conn.transaction():
        with owner_conn.cursor() as cur:
            cur.execute(f"UPDATE ops.schema_state SET version = {_NEXT}, compatible_from = {_NEXT} WHERE singleton = true")
    assert updates._schema_fits("1.0.0") is False
    refusal = updates.job_refusal("rollback", verified="1.0.0")
    assert refusal is not None and f"compatible from {_NEXT}" in refusal

def test_populated_workshop_upgrade_repairs_only_provable_attribution(pg_cluster, pg_template_db, pg_role_conn):
    from datetime import datetime, timezone
    from spoolwarden.enterprise.store.event_import import _ensure_event_month_partition

    with _fresh_owner_db(pg_cluster) as (db_name, owner):
        assert migrate.run_migrations(owner, to_version=7, render=False, pre_dump=False) == 7
        # Seed the journal first so the actual v8 migration creates its original historical projections.
        with owner.transaction(), owner.cursor() as cur:
            _ensure_event_month_partition(cur, datetime.now(timezone.utc), None)
            def event(event_id, kind, clock, *, actor=None, origin="dataset", entry=None, ended=None):
                data = {"inventory_authority": origin, "spool": "17", "spool_registered": "birth", "printer": "P"}
                if entry:
                    data.update(entry=entry, grams="24")
                if ended is not None:
                    data["ended"] = str(ended)
                cur.execute(
                    "INSERT INTO audit.event(id,kind,at,severity,subject_type,actor_type,actor_user_id,"
                    "security,value_names,value_values,chain_version) "
                    "VALUES(%s,%s,to_timestamp(%s),'info','spool','service',%s,false,%s,%s,2)",
                    (event_id, kind, clock, actor, list(data), list(data.values())))
            event(1, "spool.loaded", 10, actor="first")
            event(2, "spool.returned", 30, actor="first")
            event(3, "spool.loaded", 40, actor="second")
            event(4, "usage.recorded", 60, entry="same", ended=20)
            event(5, "usage.recorded", 61, entry="same", ended=50)
            event(6, "usage.undone", 62, entry="same")
            event(7, "usage.undone", 63, entry="same", ended=20)
            event(8, "usage.recorded", 64, origin="other", entry="same", ended=20)
            event(9, "usage.recorded", 65, entry="future", ended=70)
            event(10, "spool.opened", 66, actor="first")
            event(11, "spool.loaded", 67, origin=" ", actor="second")
            event(12, "usage.recorded", 70, origin=" ", entry="blank", ended=68)
            event(13, "usage.recorded", 71, entry="no-clock")
            event(15, "usage.recorded", 73, origin="pruned", entry="pruned", ended=72)
        assert migrate.run_migrations(owner, to_version=8, render=False, pre_dump=False) == 8
        # Reproduce stored live v8 append-time assignment and the checkout's independent cost snapshot.
        with owner.transaction(), owner.cursor() as cur:
            cur.execute("INSERT INTO ops.workshop_fact(event_id,kind,at,origin,spool,registered,person,provenance) "
                        "VALUES(14,'spool.loaded',to_timestamp(71),'pruned','17','birth','first','verified_actor')")
            cur.execute("UPDATE ops.workshop_fact SET department='original' WHERE event_id=1")
            cur.execute("UPDATE ops.workshop_fact SET person='second',department='wrong',evidence=3,"
                        "provenance='checkout' WHERE kind='usage.recorded'")
        inspect = pg_role_conn("postgres", dbname=db_name, autocommit=True)
        journal = "SELECT to_jsonb(e) - 'unchained_security' FROM audit.event e ORDER BY id"  # the rows without the later marker
        before = inspect.execute(journal).fetchall()
        assert len(before) == 14
        assert inspect.execute("SELECT person,evidence,department FROM ops.workshop_fact WHERE event_id=4").fetchone() == (
            "second", 3, "wrong")
        assert migrate.run_migrations(owner, pre_dump=False) == _LATEST
        assert inspect.execute(journal).fetchall() == before
        assert inspect.execute("SELECT version,compatible_from FROM ops.schema_state").fetchone() == (_LATEST, 4)
        rows = inspect.execute("SELECT event_id,person,department,evidence,reversed_by FROM ops.workshop_fact").fetchall()
        facts = {event_id: (who, department, evidence, reversal) for event_id, who, department, evidence, reversal in rows}
        assert facts[4] == ("first", "original", 1, 7)
        assert facts[5] == ("second", None, 3, None)
        assert facts[7] == ("first", "original", 4, None)
        assert facts[10][0] == "first"
        assert all(facts[event_id] == (None, None, None, None) for event_id in (6, 8, 9, 12, 13, 15))
        assert migrate.run_migrations(owner, pre_dump=False) == _LATEST
        inspect.close()


def test_pg_a_slow_dump_before_a_migration_keeps_the_session(pg_cluster, pg_template_db, monkeypatch):
    """The owner role's idle limit is 60 s; here it is half a second, and the dump takes three times that."""
    with _fresh_owner_db(pg_cluster) as (_db_name, db):
        assert migrate.run_migrations(db, to_version=38, render=False, pre_dump=False) == 38
        db.execute("SET idle_in_transaction_session_timeout = '500ms'")
        dumped = []
        monkeypatch.setattr(migrate, "_take_pre_migrate_dump", lambda *v: (time.sleep(1.5), dumped.append(v)))
        assert migrate.run_migrations(db) == _LATEST
        assert dumped == [(38, _LATEST)]


def test_pg_a_server_that_refuses_md5_is_set_up(pg_cluster, pg_template_db):
    """A server in FIPS mode refuses md5(); here the right to call it is taken away."""
    import psycopg

    with _fresh_owner_db(pg_cluster) as (db_name, db):
        with psycopg.connect(host=pg_cluster.connect_host, port=pg_cluster.port, dbname=db_name, user="postgres",
                             autocommit=True) as admin:
            admin.execute("REVOKE EXECUTE ON FUNCTION pg_catalog.md5(text), pg_catalog.md5(bytea) FROM PUBLIC")
        assert migrate.run_migrations(db, pre_dump=False) == _LATEST

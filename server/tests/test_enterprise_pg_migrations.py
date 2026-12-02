"""Tests for transactional PostgreSQL migrations, expand/contract lint, older-release rules, and updater rollback guard."""
from __future__ import annotations

import base64
import hashlib
import io
import secrets
import shutil
import tarfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from filament_kit import config, modules, release, updates
from filament_kit.enterprise.store import errors as store_errors, migrate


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
    cfg["modules"] = {n: n in on for n in modules.MODULES}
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
                "sw_helper_r, sw_helper_w, sw_backup"
            ).format(sql.Identifier(db_name))
        )
    # the catalogue grants bootstrap.sql gives the spoolwarden database (the RLS gate refuses a database without them)
    from filament_kit.enterprise.store import remote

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
    assert migrate.schema_requirement() == (5, 4)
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
    # Release requires schema 5: any DB version >= 5 with compatible_from <= 5 fits.
    migrate.check_compatibility(5, 4)
    migrate.check_compatibility(5, 5)
    migrate.check_compatibility(9, 4)

    with pytest.raises(store_errors.SchemaIncompatibleError, match="older than this Hub requires"):
        migrate.check_compatibility(3, 3)
    with pytest.raises(store_errors.SchemaIncompatibleError, match="older than this Hub requires"):
        migrate.check_compatibility(4, 4)
    with pytest.raises(store_errors.SchemaIncompatibleError, match="newer than this Hub supports"):
        migrate.check_compatibility(6, 6)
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
    cfg = _save_cfg(("spoolman", "server", "updates"))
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
        assert ver == 5

        with owner_conn.cursor() as cur:
            cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
            assert cur.fetchone() == (5, 4)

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

        # Idempotent re-run keeps ctx.key untouched and returns 5.
        assert migrate.run_migrations(owner_conn, pre_dump=False) == 5
        with owner_conn.cursor() as cur:
            cur.execute("SELECT ikey, okey FROM ctx.key WHERE singleton = true")
            ikey2, okey2 = cur.fetchone()
            assert bytes(ikey2) == ikey1 and bytes(okey2) == okey1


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

        # Finish migrating to 5 with render=True.
        assert migrate.run_migrations(owner_conn, render=True, pre_dump=False) == 5
        with owner_conn.cursor() as cur:
            cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
            assert cur.fetchone() == (5, 4)
            cur.execute("SELECT version FROM ops.schema_migration ORDER BY version")
            assert [r[0] for r in cur.fetchall()] == [1, 2, 3, 4, 5]
            cur.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_catalog.pg_class "
                "WHERE oid = 'identity.app_user'::regclass"
            )
            assert cur.fetchone() == (True, True)


def test_pg_pre_dump_called_only_when_pending_on_existing_db(pg_db, pg_role_conn, tmp_path, monkeypatch):
    from filament_kit.enterprise.store import restore

    migs_dir = tmp_path / "migrations"
    shutil.copytree(migrate.MIGRATIONS_DIR, migs_dir)
    (migs_dir / "0006_extra_task.sql").write_text(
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
    assert migrate.run_migrations(owner_conn, pre_dump=True) == 6
    assert len(dumped) == 1
    assert dumped[0].name.startswith("pre-migrate-5-6-") and dumped[0].name.endswith(".dump")

    # Second run has nothing pending: no dump taken.
    assert migrate.run_migrations(owner_conn, pre_dump=True) == 6
    assert len(dumped) == 1


def test_pg_sha256_tamper_refused(pg_db, pg_role_conn, tmp_path, monkeypatch):
    migs_dir = tmp_path / "migrations"
    shutil.copytree(migrate.MIGRATIONS_DIR, migs_dir)
    p1 = migs_dir / "0001_base.sql"
    p1.write_text(p1.read_text(encoding="utf-8") + "\n-- tampered\n", encoding="utf-8")
    (migs_dir / "0006_should_not_run.sql").write_text(
        "-- kind: expand\n-- release: 1.1.0\nINSERT INTO ops.task VALUES ('tamper_test');\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", migs_dir)

    owner_conn = pg_role_conn("sw_owner")
    with pytest.raises(store_errors.StoreError, match="SHA-256 mismatch"):
        migrate.run_migrations(owner_conn, pre_dump=False)

    with owner_conn.cursor() as cur:
        cur.execute("SELECT version FROM ops.schema_state WHERE singleton = true")
        assert cur.fetchone() == (5,)
        cur.execute("SELECT 1 FROM ops.task WHERE name = 'tamper_test'")
        assert cur.fetchone() is None


def test_pg_failed_migration_rolls_back_atomically(pg_db, pg_role_conn, tmp_path, monkeypatch):
    migs_dir = tmp_path / "migrations"
    shutil.copytree(migrate.MIGRATIONS_DIR, migs_dir)
    (migs_dir / "0006_boom.sql").write_text(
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
        assert cur.fetchone() == (5, 5)


def test_pg_rls_gate_refuses_unmanaged_table_and_rolls_back(pg_db, pg_role_conn, tmp_path, monkeypatch):
    migs_dir = tmp_path / "migrations"
    shutil.copytree(migrate.MIGRATIONS_DIR, migs_dir)
    (migs_dir / "0006_unmanaged.sql").write_text(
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
        assert cur.fetchone() == (5, 5)


def test_pg_older_release_over_newer_compatible_schema_is_additive(pg_db, pg_role_conn, monkeypatch):
    from filament_kit.enterprise.store import render as render_mod

    owner_conn = pg_role_conn("sw_owner")
    # Simulate a newer release (version 6, compatible_from 4) adding a table + grant to sw_service_r.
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
                "VALUES (6, 'newer_item', 'expand', %s, '1.1.0')",
                (hashlib.sha256(b"newer").digest(),),
            )
            cur.execute("UPDATE ops.schema_state SET version = 6, compatible_from = 4 WHERE singleton = true")
            # Revoke one v5 manifest grant to verify additive render restores what its own manifest grants.
            cur.execute("REVOKE SELECT ON ops.schema_state FROM sw_backup")

    seen_additive: list[bool] = []
    real_apply = render_mod.apply_manifest

    def spy_apply(conn, *, additive=False):
        seen_additive.append(additive)
        return real_apply(conn, additive=additive)

    monkeypatch.setattr(render_mod, "apply_manifest", spy_apply)

    ver = migrate.run_migrations(owner_conn, render=True, pre_dump=False)
    assert ver == 6
    assert seen_additive == [True]

    with owner_conn.cursor() as cur:
        cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
        assert cur.fetchone() == (6, 4)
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
            cur.execute("UPDATE ops.schema_state SET version = 6, compatible_from = 6 WHERE singleton = true")

    with pytest.raises(store_errors.SchemaIncompatibleError, match="newer than this Hub supports"):
        migrate.run_migrations(owner_conn, render=True, pre_dump=False)

    with owner_conn.cursor() as cur:
        cur.execute("SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true")
        assert cur.fetchone() == (6, 6)


def test_pg_updates_schema_fits_reads_real_schema_state(pg_db, pg_role_conn, release_env, monkeypatch):
    _tmp_path, priv = release_env
    _save_cfg(("spoolman", "server", "updates", "enterprise"))
    _write_kept_release(updates.store(), priv, "1.0.0", schema_xml=b'<schema version="5" compatible_from="4"/>')
    updates._write_state(previous="1.0.0")

    owner_conn = pg_role_conn("sw_owner")
    real_read = migrate.read_schema_state
    monkeypatch.setattr(migrate, "read_schema_state", lambda conn=None: real_read(owner_conn))

    assert updates._schema_fits("1.0.0") is True

    with owner_conn.transaction():
        with owner_conn.cursor() as cur:
            cur.execute("UPDATE ops.schema_state SET version = 6, compatible_from = 4 WHERE singleton = true")
    assert updates._schema_fits("1.0.0") is True

    with owner_conn.transaction():
        with owner_conn.cursor() as cur:
            cur.execute("UPDATE ops.schema_state SET version = 6, compatible_from = 6 WHERE singleton = true")
    assert updates._schema_fits("1.0.0") is False
    refusal = updates.job_refusal("rollback", verified="1.0.0")
    assert refusal is not None and "compatible from 6" in refusal

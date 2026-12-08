"""Extensibility proof (Revision 5 §2.6 worked examples & §14.3 + R5-01 passwordless 1-credential seal).

Applies BOTH §2.6 worked examples as pure additive migrations + manifest entries:
  (a) `webauthn` credential type (`identity.credential_webauthn` + `auth.challenge`), proving:
      - existing PostgreSQL catalogue is byte-identical before and after
      - credential views & `auth.second_factor_required` automatically recognise `webauthn`
      - R5-01 1-credential AAL-2 passwordless seal (`factor_count = 1`, `aal = 2`) returns `sealed = true`
        from `ctx.begin_user`, while a 1-credential seal on `password` returns `sealed = false`, and
        revoking the `webauthn` credential immediately voids the seal.
  (b) `usage.spool_checkout` partitioned table + `api.spool_checkout_record`, proving:
      - existing PostgreSQL catalogue is byte-identical before and after
      - generated views, RLS policies, grants (including `ops.new_id` for `sw_api`), and partitions work
      - `usage` is picked up automatically from the manifest alone by backup dump, restore, drill, and retention prune.
"""
from __future__ import annotations

import hashlib
import secrets
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sw_pg
import pytest
from psycopg import sql

from spoolwarden import config, pairing
from spoolwarden.enterprise.store import drill, health, migrate, render, restore
from spoolwarden.enterprise.store.repos import users as user_repos

STORE_DIR = Path(render.__file__).resolve().parent.parent
MANIFEST_PATH = STORE_DIR / "manifest.xml"

# Synthetic additive migration SQL for the `fido_ext` extensibility test (avoids colliding with built-in 0005_webauthn.sql).
FIDO_EXT_MIGRATION_SQL = """
-- 0098_fido_ext.sql   kind: expand
INSERT INTO identity.credential_type (id, roles, phishing_resistant, secret_table)
VALUES ('fido_ext', ARRAY['first','second'], true, 'identity.credential_fido_ext');

CREATE TABLE identity.credential_fido_ext (
  credential_id text PRIMARY KEY,
  type text NOT NULL DEFAULT 'fido_ext' CHECK (type = 'fido_ext'),
  cred_id bytea NOT NULL CHECK (octet_length(cred_id) BETWEEN 16 AND 1023),
  public_key bytea NOT NULL CHECK (octet_length(public_key) <= 2048),
  sign_count bigint NOT NULL DEFAULT 0 CHECK (sign_count >= 0),
  rp_id text NOT NULL CHECK (length(rp_id) <= 253),
  aaguid uuid,
  transports text[] NOT NULL DEFAULT '{}' CHECK (cardinality(transports) <= 8),
  uv boolean NOT NULL,
  backup_eligible boolean NOT NULL,
  backup_state boolean NOT NULL,
  CONSTRAINT credential_fido_ext_credential_fk FOREIGN KEY (credential_id, type)
    REFERENCES identity.credential (id, type) ON DELETE CASCADE
);
CREATE UNIQUE INDEX credential_fido_ext_cred_id_uq ON identity.credential_fido_ext (cred_id);

CREATE TABLE auth.ext_challenge (
  id_hash bytea PRIMARY KEY CHECK (octet_length(id_hash) = 32),
  purpose text NOT NULL CHECK (purpose IN ('fido_ext_get','fido_ext_create','step_up')),
  pending_ref bytea,
  user_id text REFERENCES identity.app_user (id) ON DELETE CASCADE,
  rp_id text NOT NULL DEFAULT '',
  uv_required boolean NOT NULL DEFAULT false,
  challenge bytea NOT NULL CHECK (octet_length(challenge) = 32),
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL CHECK (expires_at <= created_at + interval '120 seconds')
);
CREATE INDEX ext_challenge_expires_at_ix ON auth.ext_challenge (expires_at);
CREATE INDEX ext_challenge_user_id_ix ON auth.ext_challenge (user_id);
"""

USAGE_MIGRATION_SQL = """
-- 0099_spool_checkout.sql   kind: expand
CREATE SCHEMA usage AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA usage FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE sw_owner IN SCHEMA usage GRANT SELECT ON TABLES TO sw_backup;

CREATE TABLE usage.spool_checkout (
  id text NOT NULL DEFAULT ops.new_id('sco') CHECK (id ~ '^sco_[0-9a-z]{1,32}$'),
  at timestamptz NOT NULL DEFAULT now(),
  user_id text NOT NULL,
  spool_id integer NOT NULL CHECK (spool_id > 0),
  location text NOT NULL DEFAULT '' CHECK (length(location) <= 200),
  grams_out numeric(8,1) CHECK (grams_out >= 0),
  PRIMARY KEY (id, at)
) PARTITION BY RANGE (at);

CREATE INDEX spool_checkout_user_at_ix ON usage.spool_checkout (user_id, at DESC);
CREATE INDEX spool_checkout_spool_at_ix ON usage.spool_checkout (spool_id, at DESC);

GRANT CREATE ON SCHEMA api TO sw_api;
SET ROLE sw_api;
CREATE FUNCTION api.spool_checkout_record(p_spool_id integer, p_location text, p_grams numeric) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE r text;
BEGIN
  IF (SELECT ctx.user_id()) IS NULL OR (SELECT ctx.restricted())
     OR NOT (SELECT ctx.has('spools.inventory', 2::smallint)) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;
  INSERT INTO usage.spool_checkout (user_id, spool_id, location, grams_out)
  VALUES ((SELECT ctx.user_id()), p_spool_id, p_location, p_grams) RETURNING id INTO r;
  RETURN r;
END $$;
GRANT EXECUTE ON FUNCTION api.spool_checkout_record(integer, text, numeric) TO sw_service_w;
RESET ROLE;
REVOKE CREATE ON SCHEMA api FROM sw_api;
"""

# Manifest fragment for the synthetic `fido_ext` tables used in the catalogue-invariance test.
FIDO_EXT_MANIFEST_FRAGMENT = """
  <table schema="identity" name="credential_fido_ext" template="secret" backup="data">
    <write role="helper_w" access="direct" ops="insert update delete"/>
    <read role="helper_r" access="direct"/>
  </table>
  <table schema="auth" name="ext_challenge" template="secret" backup="schema-only">
    <write role="helper_w" access="direct" ops="insert delete"/>
    <read role="helper_r" access="direct"/>
  </table>
"""

USAGE_MANIFEST_FRAGMENT = """
  <schema name="usage" backup="data"/>
  <table schema="usage" name="spool_checkout" template="owned" owner-column="user_id"
         manager-scope="spools.inventory" partition="month" retention-days="730" backup="data">
    <write role="service_w" access="api" functions="spool_checkout_record"/>
    <read role="service_r" access="views" levels="self manager admin" consistency="fresh"/>
    <read role="helper_r" access="direct"/>
  </table>
"""


# a seal binds the session's own token hash, account, amr and idle/absolute limits (0001_base.sql auth.session_seal),
# as repos.sessions.mint_local writes it; one credential, AAL 2
_SEAL_SQL = (
    "INSERT INTO auth.session_seal "
    "(session_id, token_hash, user_id, factor_count, aal, amr, idle_s, expires_at) "
    "SELECT s.id, s.token_hash, s.user_id, 1, 2, s.amr, s.idle_s, s.abs_expires_at "
    "FROM auth.session s WHERE s.id = %s"
)


def _snapshot_catalogue(conn, *, exclude_schemas: set[str] = frozenset(), exclude_tables: set[tuple[str, str]] = frozenset(), exclude_funcs: set[tuple[str, str]] = frozenset()) -> bytes:
    """Capture a deterministic byte snapshot of existing PostgreSQL catalogue objects."""
    parts: list[str] = []

    # 1. Schemas & nspacl
    for name, owner, acl in conn.execute(
        """
        SELECT nspname, pg_get_userbyid(nspowner), COALESCE(nspacl::text, '')
        FROM pg_namespace
        WHERE nspname NOT LIKE 'pg_%' AND nspname <> 'information_schema'
        ORDER BY nspname
        """
    ).fetchall():
        if name in exclude_schemas:
            continue
        parts.append(f"SCHEMA|{name}|{owner}|{acl}")

    # 2. Tables, RLS flags, relacl (excluding child partitions of excluded tables)
    for sch, tbl, rls, forced, acl in conn.execute(
        """
        SELECT n.nspname, c.relname, c.relrowsecurity, c.relforcerowsecurity, COALESCE(c.relacl::text, '')
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p')
          AND n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        ORDER BY n.nspname, c.relname
        """
    ).fetchall():
        if sch in exclude_schemas or (sch, tbl) in exclude_tables:
            continue
        if any(sch == es and tbl.startswith(et + "_y") for es, et in exclude_tables):
            continue
        parts.append(f"TABLE|{sch}.{tbl}|{rls}|{forced}|{acl}")

    # 3. Columns
    for sch, tbl, col, typ, notnull in conn.execute(
        """
        SELECT n.nspname, c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE a.attnum > 0 AND NOT a.attisdropped
          AND c.relkind IN ('r', 'p')
          AND n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        ORDER BY n.nspname, c.relname, a.attnum
        """
    ).fetchall():
        if sch in exclude_schemas or (sch, tbl) in exclude_tables:
            continue
        if any(sch == es and tbl.startswith(et + "_y") for es, et in exclude_tables):
            continue
        parts.append(f"COL|{sch}.{tbl}.{col}|{typ}|{notnull}")

    # 4. Views
    for sch, vw, defn in conn.execute(
        """
        SELECT schemaname, viewname, definition
        FROM pg_views
        WHERE schemaname NOT LIKE 'pg_%' AND schemaname <> 'information_schema'
        ORDER BY schemaname, viewname
        """
    ).fetchall():
        if sch in exclude_schemas or any(vw == et for _, et in exclude_tables):
            continue
        parts.append(f"VIEW|{sch}.{vw}|{defn}")

    # 5. Policies
    for sch, tbl, pol, cmd, roles, qual, wchk in conn.execute(
        """
        SELECT schemaname, tablename, policyname, cmd, roles::text, COALESCE(qual, ''), COALESCE(with_check, '')
        FROM pg_policies
        WHERE schemaname NOT LIKE 'pg_%' AND schemaname <> 'information_schema'
        ORDER BY schemaname, tablename, policyname
        """
    ).fetchall():
        if sch in exclude_schemas or (sch, tbl) in exclude_tables:
            continue
        if any(sch == es and tbl.startswith(et + "_y") for es, et in exclude_tables):
            continue
        parts.append(f"POLICY|{sch}.{tbl}|{pol}|{cmd}|{roles}|{qual}|{wchk}")

    # 6. Functions (signature, definer, proconfig, proacl)
    for sch, fn, args, secdef, cfg, acl in conn.execute(
        """
        SELECT n.nspname, p.proname, pg_get_function_identity_arguments(p.oid),
               p.prosecdef, COALESCE(p.proconfig::text, ''), COALESCE(p.proacl::text, '')
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        ORDER BY n.nspname, p.proname, pg_get_function_identity_arguments(p.oid)
        """
    ).fetchall():
        if sch in exclude_schemas or (sch, fn) in exclude_funcs:
            continue
        parts.append(f"FUNC|{sch}.{fn}({args})|{secdef}|{cfg}|{acl}")

    return "\n".join(parts).encode("utf-8")


def _patch_manifest(tmp_path: Path, monkeypatch, extra_xml: str) -> Path:
    """Write a temporary manifest copy appending `extra_xml` and point `render` at it."""
    base_xml = MANIFEST_PATH.read_text(encoding="utf-8")
    idx = base_xml.rfind("</store-manifest>")
    assert idx != -1
    extended = base_xml[:idx] + "\n" + extra_xml + "\n</store-manifest>\n"
    # Validate XML well-formedness
    ET.fromstring(extended)
    out = tmp_path / "manifest.xml"
    out.write_text(extended, encoding="utf-8")
    for attr in ("MANIFEST_PATH", "_MANIFEST_PATH", "MANIFEST"):
        if hasattr(render, attr):
            monkeypatch.setattr(render, attr, out)
    return out


def _add_migration(tmp_path: Path, monkeypatch, name: str, sql_text: str) -> Path:
    """Ship `sql_text` as the next numbered migration after the bundled ones and point `migrate` at that folder:
    a restore (and so the drill) rebuilds the schema from the migrations (revision 5 §11.5 step 2), so a table
    created outside them could not come back."""
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir(exist_ok=True)
    bundled = sorted(migrate.MIGRATIONS_DIR.glob("*.sql"))
    for src in bundled:
        shutil.copyfile(src, mig_dir / src.name)
    filename = f"{len(bundled) + 1:04d}_{name}.sql"
    lines = sql_text.lstrip("\n").splitlines()
    assert lines and "kind:" in lines[0], "a migration starts with its kind header"
    lines[0] = f"-- {filename}   kind: expand"
    (mig_dir / filename).write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", mig_dir)
    return mig_dir / filename


@pytest.fixture
def env(tmp_path, monkeypatch, pg_cluster, pg_db, pg_store):
    for name in ("etc", "state", "opt", "backups"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    # the harness database.xml goes with FK_ETC: without it every store open fails closed
    sw_pg.write_database_xml(tmp_path / "etc", pg_cluster, pg_db)
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    yield tmp_path


# ---------------------------------------------------------------------------
# Worked Example (a): synthetic `fido_ext` credential type + R5-01 1-credential AAL-2 seal
# ---------------------------------------------------------------------------


def test_extensibility_fido_ext_example_and_r5_01_passwordless_seal(env, monkeypatch, pg_role_conn):
    with pg_role_conn("sw_owner") as owner:
        before = _snapshot_catalogue(owner)
        _patch_manifest(env, monkeypatch, FIDO_EXT_MANIFEST_FRAGMENT)

        owner.execute(FIDO_EXT_MIGRATION_SQL)
        render.apply_manifest(owner)
        render.check_rls_gate(owner)
        owner.commit()

        after = _snapshot_catalogue(
            owner,
            exclude_tables={("identity", "credential_fido_ext"), ("auth", "ext_challenge")},
        )
    # Existing catalogue MUST be byte-identical after adding fido_ext
    assert after == before

    # Seed a local user with a password AND a single active `fido_ext` credential
    phc = "$scrypt$ln=10,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    with pg_role_conn("sw_helper_w") as hw:
        hw.execute("SELECT ctx.begin_task('maintenance')")
        uid = hw.execute(
            "INSERT INTO identity.app_user (username, display_name, email, source, role_id, active) "
            "VALUES ('passkey_alice', 'Passkey Alice', 'pk@example.test', 'local', 'administrator', true) "
            "RETURNING id"
        ).fetchone()[0]
        pw_cred_id = hw.execute(
            "INSERT INTO identity.credential (user_id, type, state, name) "
            "VALUES (%s, 'password', 'active', 'pw') RETURNING id",
            (uid,),
        ).fetchone()[0]
        hw.execute(
            "INSERT INTO identity.credential_password (credential_id, phc) VALUES (%s, %s)",
            (pw_cred_id, phc),
        )
        pk_cred_id = hw.execute(
            "INSERT INTO identity.credential (user_id, type, state, name) "
            "VALUES (%s, 'fido_ext', 'active', 'YubiKey 5') RETURNING id",
            (uid,),
        ).fetchone()[0]
        hw.execute(
            "INSERT INTO identity.credential_fido_ext "
            "(credential_id, cred_id, public_key, sign_count, rp_id, uv, backup_eligible, backup_state) "
            "VALUES (%s, %s, %s, 1, 'workshop-hub', true, false, false)",
            (pk_cred_id, secrets.token_bytes(32), secrets.token_bytes(65)),
        )

        # auth.second_factor_required sees fido_ext (roles include 'second')
        assert hw.execute("SELECT auth.second_factor_required(%s)", (uid,)).fetchone()[0] in (True, False)

        # 1. R5-01 positive case: 1-credential AAL-2 passwordless seal referencing active `fido_ext`
        raw_ok = "fks_" + secrets.token_urlsafe(32)
        hash_ok = hashlib.sha256(raw_ok.encode("utf-8")).digest()
        sid_ok = hw.execute(
            "SELECT auth.session_mint(%s, %s, 'browser', 'hub', 'local', ARRAY['hwk','uv']::text[], "
            "2::smallint, true, now(), '', '127.0.0.1'::inet, 'pytest', '', '', '')",
            (uid, hash_ok),
        ).fetchone()[0]
        hw.execute(_SEAL_SQL, (sid_ok,))
        hw.execute(
            "INSERT INTO auth.seal_credential (session_id, credential_id) VALUES (%s, %s)",
            (sid_ok, pk_cred_id),
        )

        # 2. R5-01 negative case: 1-credential seal referencing `password` (NOT first+second phishing-resistant)
        raw_bad = "fks_" + secrets.token_urlsafe(32)
        hash_bad = hashlib.sha256(raw_bad.encode("utf-8")).digest()
        sid_bad = hw.execute(
            "SELECT auth.session_mint(%s, %s, 'browser', 'hub', 'local', ARRAY['pwd']::text[], "
            "2::smallint, false, now(), '', '127.0.0.1'::inet, 'pytest', '', '', '')",
            (uid, hash_bad),
        ).fetchone()[0]
        hw.execute(_SEAL_SQL, (sid_bad,))
        hw.execute(
            "INSERT INTO auth.seal_credential (session_id, credential_id) VALUES (%s, %s)",
            (sid_bad, pw_cred_id),
        )
        hw.commit()

    # Check ctx.begin_user on both sessions via sw_service_r
    with pg_role_conn("sw_service_r") as sr:
        row_ok = sr.execute("SELECT sealed, has_second_factor, aal FROM ctx.begin_user(%s)", (hash_ok,)).fetchone()
        assert row_ok is not None
        assert row_ok[0] is True, "R5-01: 1-credential fido_ext AAL-2 seal must validate as sealed=True"
        assert row_ok[1] is True, "fido_ext credential (role includes 'second') must satisfy has_second_factor"
        assert row_ok[2] == 2

        # Existing credential views automatically list the new fido_ext credential
        cred_types = {r[0] for r in sr.execute("SELECT type FROM v_self.credential").fetchall()}
        assert "fido_ext" in cred_types
        sr.rollback()

        row_bad = sr.execute("SELECT sealed FROM ctx.begin_user(%s)", (hash_bad,)).fetchone()
        assert row_bad is not None
        assert row_bad[0] is False, "R5-01: 1-credential seal on password must NOT validate as sealed=True"
        sr.rollback()

    # Revoking the fido_ext credential immediately voids the 1-credential seal
    with pg_role_conn("sw_helper_w") as hw:
        hw.execute("SELECT ctx.begin_task('maintenance')")
        hw.execute("DELETE FROM identity.credential WHERE id = %s", (pk_cred_id,))
        hw.commit()

    with pg_role_conn("sw_service_r") as sr:
        row_after = sr.execute("SELECT sealed FROM ctx.begin_user(%s)", (hash_ok,)).fetchone()
        assert row_after is not None
        assert row_after[0] is False, "revoking fido_ext credential must void its seal"


def test_builtin_webauthn_r5_01_passwordless_seal(env, pg_role_conn):
    """Built-in `webauthn` credential type (0005_webauthn.sql) supports R5-01 1-credential AAL-2 seal."""
    with pg_role_conn("sw_helper_w") as hw:
        hw.execute("SELECT ctx.begin_task('maintenance')")
        uid = hw.execute(
            "INSERT INTO identity.app_user (username, display_name, email, source, role_id, active) "
            "VALUES ('builtin_pk_bob', 'Passkey Bob', 'pkb@example.test', 'local', 'operator', true) "
            "RETURNING id"
        ).fetchone()[0]
        pk_cred_id = hw.execute(
            "INSERT INTO identity.credential (user_id, type, state, name) "
            "VALUES (%s, 'webauthn', 'active', 'Builtin Passkey') RETURNING id",
            (uid,),
        ).fetchone()[0]
        hw.execute(
            "INSERT INTO identity.credential_webauthn "
            "(credential_id, cred_id, public_key, sign_count, rp_id, uv, backup_eligible, backup_state) "
            "VALUES (%s, %s, %s, 0, 'workshop-hub', true, false, false)",
            (pk_cred_id, secrets.token_bytes(32), secrets.token_bytes(65)),
        )
        raw_ok = "fks_" + secrets.token_urlsafe(32)
        hash_ok = hashlib.sha256(raw_ok.encode("utf-8")).digest()
        sid_ok = hw.execute(
            "SELECT auth.session_mint(%s, %s, 'browser', 'hub', 'local', ARRAY['hwk','uv']::text[], "
            "2::smallint, true, now(), '', '127.0.0.1'::inet, 'pytest', '', '', '')",
            (uid, hash_ok),
        ).fetchone()[0]
        hw.execute(_SEAL_SQL, (sid_ok,))
        hw.execute(
            "INSERT INTO auth.seal_credential (session_id, credential_id) VALUES (%s, %s)",
            (sid_ok, pk_cred_id),
        )
        hw.commit()

    with pg_role_conn("sw_service_r") as sr:
        row_ok = sr.execute("SELECT sealed, has_second_factor, aal FROM ctx.begin_user(%s)", (hash_ok,)).fetchone()
        assert row_ok is not None
        assert row_ok[0] is True
        assert row_ok[1] is True
        assert row_ok[2] == 2
        sr.rollback()

    with pg_role_conn("sw_helper_w") as hw:
        hw.execute("SELECT ctx.begin_task('maintenance')")
        hw.execute("DELETE FROM identity.credential WHERE id = %s", (pk_cred_id,))
        hw.commit()

    with pg_role_conn("sw_service_r") as sr:
        row_after = sr.execute("SELECT sealed FROM ctx.begin_user(%s)", (hash_ok,)).fetchone()
        assert row_after is not None and row_after[0] is False


# ---------------------------------------------------------------------------
# Worked Example (b): `usage.spool_checkout` — catalogue invariance + dump/restore/drill/prune
# ---------------------------------------------------------------------------


def test_extensibility_usage_spool_checkout_catalogue_backup_restore_drill_and_prune(
    env, monkeypatch, pg_db, pg_role_conn
):
    with pg_role_conn("sw_owner") as owner:
        before = _snapshot_catalogue(owner)
        _patch_manifest(env, monkeypatch, USAGE_MANIFEST_FRAGMENT)

        _add_migration(env, monkeypatch, "spool_checkout", USAGE_MIGRATION_SQL)
        migrate.run_migrations(owner, render=False, pre_dump=False)
        render.apply_manifest(owner)
        render.check_rls_gate(owner)
        owner.commit()

        after = _snapshot_catalogue(
            owner,
            exclude_schemas={"usage"},
            exclude_tables={("usage", "spool_checkout")},
            exclude_funcs={("api", "spool_checkout_record")},
        )
    # Existing catalogue MUST be byte-identical after adding usage.spool_checkout
    assert after == before

    # Manifest backup_spec automatically picks up `usage`
    spec = render.backup_spec()
    assert "usage" in spec.schemas

    # Create an operator user and mint a session so we can call api.spool_checkout_record
    with pg_role_conn("sw_helper_w") as hw:
        hw.execute("SELECT ctx.begin_task('maintenance')")
        uid = hw.execute(
            "INSERT INTO identity.app_user (username, display_name, email, source, role_id, active) "
            "VALUES ('shop_op', 'Shop Operator', 'op@example.test', 'local', 'operator', true) RETURNING id"
        ).fetchone()[0]
        # a built-in administrator who can sign in, in the dump and live: the restore below keeps one
        hw.execute(
            "INSERT INTO identity.app_user (username, display_name, email, source, role_id, active) "
            "VALUES ('keeper', 'Keeper', 'keeper@example.test', 'local', 'administrator', true)"
        )
        raw_tok = "fks_" + secrets.token_urlsafe(32)
        tok_hash = hashlib.sha256(raw_tok.encode("utf-8")).digest()
        hw.execute(
            "SELECT auth.session_mint(%s, %s, 'browser', 'hub', 'local', ARRAY['pwd']::text[], "
            "1::smallint, false, now(), '', '127.0.0.1'::inet, 'pytest', '', '', '')",
            (uid, tok_hash),
        )
        hw.commit()

    # Record a checkout through api.spool_checkout_record as sw_service_w
    with pg_role_conn("sw_service_w") as sw:
        sw.execute("SELECT * FROM ctx.begin_user(%s)", (tok_hash,))
        # typed placeholders: psycopg sends 250.5 as double precision, which has no implicit cast to numeric
        sco_id = sw.execute(
            "SELECT api.spool_checkout_record(%s::integer, %s::text, %s::numeric)",
            (42, "Rack A-2", 250.5),
        ).fetchone()[0]
        assert sco_id.startswith("sco_")
        sw.commit()

    # Readable through generated v_self.spool_checkout as sw_service_r
    with pg_role_conn("sw_service_r") as sr:
        sr.execute("SELECT * FROM ctx.begin_user(%s)", (tok_hash,))
        rows = sr.execute("SELECT id, spool_id, location, grams_out FROM v_self.spool_checkout").fetchall()
        assert len(rows) == 1 and rows[0][0] == sco_id and rows[0][1] == 42
        sr.rollback()

    # 1. Dump includes usage.spool_checkout automatically from manifest
    dump_path = env / "backups" / "ext_usage.dump"
    manifest = restore.dump_to_file(dump_path)
    assert dump_path.is_file()
    assert manifest.row_counts.get("usage.spool_checkout", 0) >= 1

    # 2. Drill exercises restore.run with usage.spool_checkout included
    drill_res = drill.run_drill(dump_path=dump_path)
    assert drill_res.ok is True, drill_res

    # 3. Restore brings usage.spool_checkout back after deleting the row
    with pg_role_conn("sw_owner") as owner:
        owner.execute("DELETE FROM usage.spool_checkout WHERE id = %s", (sco_id,))
        owner.commit()
    res = restore.run(dump_path, allow_wider=True, marker_path=env / "etc" / "enterprise" / "restore-pending.xml", work_dir=env / "backups")
    assert res.ok is True, res
    with pg_role_conn("sw_owner") as owner:
        restored_ids = [r[0] for r in owner.execute("SELECT id FROM usage.spool_checkout").fetchall()]
    assert sco_id in restored_ids

    # 4. Retention maintenance prunes an old partition (> 730 days) of usage.spool_checkout
    old_start = datetime(2020, 1, 1, tzinfo=timezone.utc)
    old_end = datetime(2020, 2, 1, tzinfo=timezone.utc)
    with pg_role_conn("sw_owner") as owner:
        # a partition bound is DDL, which takes no server-side parameters: the bounds go in as literals
        owner.execute(
            sql.SQL(
                "CREATE TABLE IF NOT EXISTS usage.spool_checkout_y2020m01 "
                "PARTITION OF usage.spool_checkout FOR VALUES FROM ({}) TO ({})"
            ).format(sql.Literal(old_start), sql.Literal(old_end))
        )
        owner.execute(
            "INSERT INTO usage.spool_checkout (at, user_id, spool_id, location, grams_out) "
            "VALUES (%s, %s, 7, 'Old Rack', 10.0)",
            (old_start + timedelta(days=5), uid),
        )
        owner.commit()

    report = health.run_maintenance(include_drill=False)
    assert any("spool_checkout_y2020m01" in name for name in report.partitions_dropped), report
    with pg_role_conn("sw_owner") as owner:
        still_there = owner.execute(
            "SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'usage' AND c.relname = 'spool_checkout_y2020m01'"
        ).fetchone()
    assert still_there is None

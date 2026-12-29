"""W01 T08-1 on a filled PostgreSQL database (AT08-1): the dump manifest's row counts are a superuser's counts from
the same snapshot, and a planted secret is found in the decrypted archive only where its own file is (D516, D522)."""
from __future__ import annotations

import base64
import hashlib
import io
import zipfile

import pytest

from sw_epg import _rows
from spoolwarden import backup_crypt, config, datastore_mode as dm
from spoolwarden.backup import archive, policy
from spoolwarden.enterprise.secrets_store import encrypt_secret
from spoolwarden.enterprise.store import render, restore
from spoolwarden.enterprise.store.errors import StoreError

pytestmark = pytest.mark.datastore_record      # the epg fixture binds a record of its own

ETC, STATE, WEB, STATION = (name for name, _ in policy.roots())  # backup roots: settings, Hub state, web state, station
TABLE = "inventory.vendor"                     # the dumped table whose row security policy is the planted fault
DUMP = "enterprise/spoolwarden.dump"           # the dump's member in the archive
SQL_PLACE = DUMP + " as SQL"                   # the place name of what pg_restore writes from that member
PASSWORD = "planted-backup-password-7d20c4"    # made-up backup password, also a secret to search for
KEPT = {                                       # class -> (root, path, made-up secret) of the files D516 keeps
    "C23": (STATION, "station_token", "planted-station-token-4e1c9a7f2b"),
    "C31": (WEB, "kit_token", "planted-web-kit-token-b83d15c6e0"),
    "C32": (STATE, "intake_kit_token", "planted-intake-kit-token-92af6d03"),
    "C33": (STATE, "cli_kit_token", "planted-cli-kit-token-5c70e1b9a4"),
}
LEFT_OUT = {                                   # (root, path) -> made-up secret of a file no backup holds
    (ETC, "backup_password"): PASSWORD,
    (ETC, "enterprise/master.key"): "planted-master-key-1f8b63d2c5",
    (ETC, "root-mfa"): "planted-root-factor-key-a4097e6d",
    (ETC, "reader-setup.xml"): "planted-wifi-password-c2e58b1074",
}
SEALED_SECRET = "planted-sealed-secret-6b9d24f8a1"      # made-up secret the database holds sealed
ROW_MARK = "planted-readable-row-value-3ea7c50d"        # made-up readable row value: the search must find it
SEALING_KEY = base64.urlsafe_b64encode(hashlib.sha256(b"planted sealing key").digest()).decode()  # made-up


@pytest.mark.parametrize("fault", [None, "removed", "altered"], ids=["intact", "policy-removed", "policy-altered"])
def test_the_manifest_counts_are_the_superusers_counts_of_the_same_snapshot(epg, tmp_path, monkeypatch, fault):
    psycopg = pytest.importorskip("psycopg")
    sql = psycopg.sql
    dumper = restore.pg_dump_restore
    spec = render.backup_spec()
    with epg.connect() as su:
        assert su.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]
        su.execute("DELETE FROM sw_meta.import_pending")      # a waiting conversion row stops any dump
        if fault:
            names = [row[0] for row in su.execute(
                "SELECT polname FROM pg_policy WHERE polrelid = %s::regclass AND polcmd IN ('r', '*') "
                "AND (0::oid = ANY (polroles) OR 'sw_backup'::regrole::oid = ANY (polroles))", (TABLE,))]
            assert names
            change = "DROP POLICY {} ON {}" if fault == "removed" else "ALTER POLICY {} ON {} USING (false)"
            for name in names:
                su.execute(sql.SQL(change).format(sql.Identifier(name), sql.Identifier(*TABLE.split("."))))
    if fault:
        with pytest.raises(StoreError, match=f"row level security would leave rows out of the dump: {TABLE}"):
            dumper.dump_to_file(tmp_path / "refused.dump")
        # without the product's own refusal, the comparison below has to find the short count by itself
        monkeypatch.setattr(dumper, "_refuse_filtered_tables", lambda cur, spec: None)

    superuser = {}  # "schema.table" -> the superuser's row count in the dump's snapshot
    query_metadata = dumper._query_dump_metadata

    def counted(cur, spec):
        result = query_metadata(cur, spec)
        cur.execute("SELECT pg_export_snapshot()")
        snapshot = cur.fetchone()[0]
        with epg.connect() as late:      # committed after the snapshot: in neither count
            late.execute(sql.SQL("INSERT INTO {} (payload) VALUES ('{{}}')").format(sql.Identifier(*TABLE.split("."))))
        with epg.connect() as su, su.transaction():      # autocommit: one block keeps the isolation level and snapshot
            su.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            su.execute(sql.SQL("SET TRANSACTION SNAPSHOT {}").format(sql.Literal(snapshot)))
            tables = su.execute(
                "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = ANY (%s) AND c.relkind IN ('r', 'p') AND NOT c.relispartition",
                (list(spec.schemas),),
            ).fetchall()
            for schema, table in tables:
                if f"{schema}.{table}" not in spec.exclude_table_data:
                    count = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(schema, table))
                    superuser[f"{schema}.{table}"] = su.execute(count).fetchone()[0]
        return result

    monkeypatch.setattr(dumper, "_query_dump_metadata", counted)
    manifest = dumper.dump_to_file(tmp_path / "counted.dump")

    filled = {table for table, _row in _rows("")
              if table.split(".")[0] in spec.schemas and table not in spec.exclude_table_data}
    assert TABLE in filled and all(superuser[table] > 0 for table in filled)
    assert set(manifest.row_counts) == set(superuser)
    short = {table: (count, superuser[table])
             for table, count in manifest.row_counts.items() if count != superuser[table]}
    assert short == ({TABLE: (0, 1)} if fault else {})


def forms(value: bytes) -> list[tuple[bytes, bool]]:
    """The spellings searched for, each with whether case is ignored: plain, hex and base64 at all three alignments."""
    found = [(value, False), (value.hex().encode(), True)]
    for shift in range(3):
        encoded = base64.b64encode(bytes(shift) + value)
        # only the characters that the value alone decides, whatever bytes come before and after it
        found.append((encoded[(0, 2, 3)[shift]:8 * (shift + len(value)) // 6], False))
    return found


def places(members: dict[str, bytes], value: str | bytes) -> set[str]:
    """The names of the places that hold `value` in any of its spellings, or in their own name."""
    raw = value.encode() if isinstance(value, str) else value
    hits = set()
    for place, data in members.items():
        both = place.encode() + b"\n" + data
        lowered = both.lower()
        if any((form.lower() in lowered) if any_case else (form in both) for form, any_case in forms(raw)):
            hits.add(place)
    return hits


@pytest.mark.skipif(dm.windows(), reason="a converted Hub's narrowed backup is made on Linux")
def test_a_planted_secret_is_only_where_its_own_file_is(epg, tmp_path, monkeypatch):
    dumper = restore.pg_dump_restore
    monkeypatch.setenv("SPOOLWARDEN_BACKUPS", str(tmp_path / "backups"))
    load = config.load
    monkeypatch.setattr(config, "load", lambda *a, **k: {**load(*a, **k), "inventory_backend": "none"})
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", SEALING_KEY)
    sealed = encrypt_secret("sealed:O17:private", SEALED_SECRET)
    with epg.connect() as su:
        su.execute("DELETE FROM sw_meta.import_pending")      # a waiting conversion row stops any dump
        su.execute("UPDATE ops.sealed_secret SET value_enc = %s WHERE store = 'O17' AND key = 'private'", (sealed,))
        su.execute("INSERT INTO inventory.vendor (payload) VALUES (%s)", (f'{{"name": "{ROW_MARK}"}}',))
        artifact = bytes(su.execute("SELECT data FROM production.artifact_chunk LIMIT 1").fetchone()[0])

    # a converted Hub writes no unencrypted archive (no password is saved yet)
    with pytest.raises(archive.BackupError, match="password is required"):
        archive.create(tmp_path / "refused", actor="")
    assert not list((tmp_path / "refused").iterdir())

    folders = dict(policy.roots())
    planted = [*((root, path, secret) for root, path, secret in KEPT.values()),
               *((root, path, secret) for (root, path), secret in LEFT_OUT.items())]
    for root, path, secret in planted:
        target = folders[root] / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(secret + "\n", encoding="ascii")

    out = archive.create(tmp_path / "backups", actor="", password=PASSWORD)
    assert out.name.endswith(".zip.enc") and not zipfile.is_zipfile(out)
    plain = io.BytesIO()
    with out.open("rb") as src:
        backup_crypt.decrypt_stream(src, plain, PASSWORD)
    with zipfile.ZipFile(plain) as zf:
        members = {name: zf.read(name) for name in zf.namelist()}
    dump_file = tmp_path / "unpacked.dump"
    dump_file.write_bytes(members[DUMP])
    res = dumper.subprocess.run([str(dumper.find_pg_binary("pg_restore")), "-f", "-", str(dump_file)],
                                capture_output=True, check=True, timeout=300)
    members[SQL_PLACE] = res.stdout

    # the search reaches the dump's rows: readable text, bytea (hex) and the sealed form of the database's secret
    # the dump member itself may hold a row's bytes as they are: zstd leaves what does not compress
    assert places(members, ROW_MARK) - {DUMP} == {SQL_PLACE}
    assert SQL_PLACE in places(members, artifact)
    assert places(members, sealed) - {DUMP} == {SQL_PLACE}

    for code, (root, path, secret) in KEPT.items():
        assert places(members, secret) == {f"files/{root}/{path}"}, code
    for secret in (*LEFT_OUT.values(), SEALED_SECRET, SEALING_KEY, base64.urlsafe_b64decode(SEALING_KEY)):
        assert places(members, secret) == set()

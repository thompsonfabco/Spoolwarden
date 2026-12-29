"""AT06-5: the planted differences `test_w01_t06_5.py` does not cover (broken foreign key, sequence below the highest
id, broken event chain in the database, corrupt artifact), faults planted after the import in waiting events, sealed
secrets, the imported identity, counters and references, and the store and row each finding names."""
from __future__ import annotations

import base64
import hashlib
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest

from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.import_adapters import core, payload
from test_w01_t06_5 import ADAPTERS, RUN, TABLE, check, connection, imported, row, source  # noqa: F401

CHUNKS = "production.artifact_chunk"                                                    # child of artifact_blob
VENDOR = "inventory.vendor"                                                             # a table with a counter
CONTENT = b"artifact bytes of the split installation"                                   # one stored artifact
DIGEST = hashlib.sha256(CONTENT).hexdigest()                                            # its name and id
ARTIFACTS = tuple(a for a in payload.ADAPTERS if a.codes == ("O40",))                   # the real artifact adapter
EVENT = core.Row("audit.event", (900,), {"id": 900, "kind": "auth.login"})             # one event that waits
EVENTS = (core.Adapter(("O01",), 1, ("audit.event",), lambda s: iter([EVENT])),)        # its adapter
SECRETS_TABLE = "ops.sealed_secret"                                                     # where secrets are sealed
SECRET = core.Row(SECRETS_TABLE, ("S08", ""), {"store": "S08", "key": "", core.SECRET_COLUMN: "v"})    # one secret
SECRETS = (core.Adapter(("S08",), 1, (SECRETS_TABLE,), lambda s: iter([SECRET])),)      # its adapter
SELECTION = "ops.inventory_selection"                                                   # holds the imported identity
KEY = "d" * 64                                                                          # one selection key
IDENTITY = core.Row(SELECTION, (KEY,), {"selection_key": KEY, "imported_identity": "a" * 64})     # its identity
IDENTITIES = (core.Adapter(("I05",), 1, (SELECTION,), lambda s: iter([IDENTITY]), control=(SELECTION,)),)     # adapter


def found(report) -> list[tuple[str, str, str, str]]:
    return [(f.store, f.table, f.key, f.kind) for f in report.findings]


def artifact(source: core.Source, content: bytes = CONTENT) -> None:
    """Store `content` under the digest of CONTENT, so other content is a corrupt artifact."""
    folder = source.state / "production" / "artifacts"
    folder.mkdir(parents=True)
    (folder / DIGEST).write_bytes(content)


@pytest.mark.parametrize("damage, kind", [
    (f"DELETE FROM {TABLE} WHERE printer = 'a'", "missing"),
    (f"UPDATE {TABLE} SET body = 'x' WHERE printer = 'a'", "differs"),
])
def test_a_dropped_or_changed_row_is_named_with_store_and_key(connection, source, damage, kind):
    imported(connection, source)
    connection.execute(damage)
    assert found(check(connection, source)) == [("A", TABLE, ci._canonical(row("a").key), kind)]


def test_a_broken_foreign_key_is_found(connection, source):
    chunk = core.Row(CHUNKS, (DIGEST, 0), {"digest": DIGEST, "seq": 0, "data": CONTENT, "chunk_sha256": DIGEST})
    adapters = (core.Adapter(("O40",), 1, (CHUNKS,), lambda s: iter([chunk])),)     # no blob it belongs to
    imported(connection, source, adapters)
    assert found(check(connection, source, adapters)) == [("O40", CHUNKS, ci._canonical(chunk.key), "reference")]


def test_a_sequence_below_the_highest_id_is_found(connection, source):
    vendor = core.Row(VENDOR, (7,), {"id": 7, "payload": '{"name":"a"}'})
    adapters = (core.Adapter(("A",), 1, (VENDOR,), lambda s: iter([vendor])),)
    imported(connection, source, adapters)
    assert check(connection, source, adapters).ok
    connection.execute(f"SELECT setval(pg_get_serial_sequence('{VENDOR}', 'id'), 1, false)")
    assert [(f.table, f.key, f.kind, f.source) for f in check(connection, source, adapters).findings] == [
        (VENDOR, "id", "sequence", "7")]


def test_a_broken_event_chain_in_the_database_is_found(connection, source, pg_store, pg_role_conn):
    for number in range(3):
        with pg_store["service"].write.task("maintenance") as tx:
            events_repo.append_via_api(
                tx, at=datetime.now(timezone.utc), kind="auth.login", severity="info",
                subject=("hub", f"u{number}", "User"), actor=("user", "usr_0000000000000001", "User"),
                data={"method": "local", "surface": "hub", "ip": "192.0.2.10"})
    imported(connection, source)
    assert cv.validate(connection, RUN, source, ADAPTERS).ok     # the Hub's own verifier, not the stand-in
    with pg_role_conn("postgres", autocommit=True) as tamper:
        tamper.execute("SET session_replication_role = replica")     # past the append-only triggers
        tamper.execute("UPDATE audit.event SET subject_name = 'forged' WHERE id = 2")
    report = cv.validate(connection, RUN, source, ADAPTERS)
    assert [(f.table, f.kind) for f in report.findings] == [("audit.event", "chain")]


def test_a_corrupt_staged_artifact_is_named_with_store_and_key(connection, source):
    artifact(source)
    imported(connection, source, ARTIFACTS)
    assert check(connection, source, ARTIFACTS).ok
    connection.execute("UPDATE sw_meta.import_pending SET payload = '{}' WHERE target_table = %s", (CHUNKS,))
    assert found(check(connection, source, ARTIFACTS)) == [("O40", CHUNKS, ci._canonical((DIGEST, 0)), "differs")]


def test_an_artifact_corrupt_in_the_source_is_found(connection, source):
    artifact(source, b"other bytes")
    imported(connection, source, ARTIFACTS)
    report = check(connection, source, ARTIFACTS)
    assert not report.ok and {(f.store, f.kind) for f in report.findings} == {("O40", "refused")}
    assert not report.left_out


@pytest.mark.parametrize("damage, kind", [
    ("DELETE FROM sw_meta.import_pending", "missing"),
    ("UPDATE sw_meta.import_pending SET payload = '{}'", "differs"),
])
def test_a_dropped_or_changed_waiting_event_is_named(connection, source, damage, kind):
    imported(connection, source, EVENTS)
    assert check(connection, source, EVENTS).ok
    connection.execute(damage)
    assert found(check(connection, source, EVENTS)) == [("O01", "audit.event", ci._canonical(EVENT.key), kind)]


def sealed(name: str, value: str) -> str:
    """A stand-in seal in the form the column takes; it opens only under the name it was made for."""
    return "enc:v1:" + base64.b64encode(f"{name}|{value}".encode()).decode("ascii")


def unsealed(name: str, stored: str) -> str:
    bound, value = base64.b64decode(stored.removeprefix("enc:v1:")).decode().split("|")
    if bound != name:
        raise secrets_store.SecretsError("sealed under another name")
    return value


@pytest.mark.parametrize("damage, parameters, kind", [
    (f"DELETE FROM {SECRETS_TABLE}", (), "missing"),
    (f"UPDATE {SECRETS_TABLE} SET value_enc = %s", (sealed("sealed:S08:", "other"),), "differs"),
    (f"UPDATE {SECRETS_TABLE} SET value_enc = %s", (sealed("sealed:S09:", "v"),), "differs"),      # does not open
])
def test_a_lost_or_changed_secret_is_named_without_a_digest(connection, source, monkeypatch, damage, parameters, kind):
    monkeypatch.setattr(secrets_store, "encrypt_secret", sealed)
    monkeypatch.setattr(secrets_store, "decrypt_secret", unsealed)
    ci.open_run(connection, RUN, "cut-2", SECRETS)
    ci.import_all(connection, connection, RUN, source, SECRETS)
    assert check(connection, source, SECRETS).ok
    connection.execute(damage, parameters)
    report = check(connection, source, SECRETS)
    assert found(report) == [("S08", SECRETS_TABLE, ci._canonical(SECRET.key), kind)]
    assert (report.findings[0].source, report.findings[0].target) == ("", "")


@pytest.mark.parametrize("damage, kind", [
    (f"DELETE FROM {SELECTION} WHERE selection_key = '{KEY}'", "missing"),
    (f"UPDATE {SELECTION} SET imported_identity = repeat('b', 64) WHERE selection_key = '{KEY}'", "differs"),
    (f"UPDATE {SELECTION} SET generation = generation + 1 WHERE selection_key = '{KEY}'", "differs"),     # rotated
])
def test_a_lost_changed_or_unbound_identity_is_named(connection, source, damage, kind):
    imported(connection, source, IDENTITIES)
    assert check(connection, source, IDENTITIES).ok
    connection.execute(damage)
    assert found(check(connection, source, IDENTITIES)) == [("I05", SELECTION, ci._canonical(IDENTITY.key), kind)]


def test_a_counter_below_an_id_the_source_used_and_deleted_is_found(connection, source):
    with closing(sqlite3.connect(source.inventory / "inventory.db")) as db, db:
        db.execute("CREATE TABLE vendor (id INTEGER PRIMARY KEY AUTOINCREMENT)")
        db.execute("INSERT INTO vendor (id) VALUES (12)")
        db.execute("DELETE FROM vendor")
    vendor = core.Row(VENDOR, (7,), {"id": 7, "payload": '{"name":"a"}'})
    adapters = (core.Adapter(("A",), 1, (VENDOR,), lambda s: iter([vendor])),)
    imported(connection, source, adapters)
    assert check(connection, source, adapters).ok
    connection.execute(f"SELECT setval(pg_get_serial_sequence('{VENDOR}', 'id'), 7)")     # past the table, not the source
    assert [(f.table, f.key, f.kind, f.source, f.target) for f in check(connection, source, adapters).findings] == [
        (VENDOR, "id", "sequence", "12", "7")]


def test_a_parent_the_database_loses_after_the_import_is_found(connection, source):
    connection.execute("INSERT INTO production.artifact_blob (digest, byte_length, chunk_count) VALUES (%s, %s, 1)",
                       (DIGEST, len(CONTENT)))
    chunk = core.Row(CHUNKS, (DIGEST, 0), {"digest": DIGEST, "seq": 0, "data": CONTENT, "chunk_sha256": DIGEST})
    adapters = (core.Adapter(("O40",), 1, (CHUNKS,), lambda s: iter([chunk])),)     # the blob is not the source's
    imported(connection, source, adapters)
    assert check(connection, source, adapters).ok
    connection.execute("DELETE FROM production.artifact_blob")
    assert found(check(connection, source, adapters)) == [("O40", CHUNKS, ci._canonical(chunk.key), "reference")]


def test_a_refused_record_the_owner_accepted_is_left_out(connection, source):
    """D510: a record an adapter refuses passes the validation only on the owner's yes, and is shown as left out."""
    artifact(source, b"other bytes")
    imported(connection, source, ARTIFACTS)
    refused = core.run(ARTIFACTS[0], source).refused
    accepted = {cv.line_digest(cv.refusal_line(r)) for r in refused}
    report = cv.validate(connection, RUN, source, ARTIFACTS, trail=lambda connection: True, accepted=accepted)
    assert refused and report.ok and [f.kind for f in report.left_out] == ["refused"] * len(refused)
    assert '"left_out"' in cv.describe(report)

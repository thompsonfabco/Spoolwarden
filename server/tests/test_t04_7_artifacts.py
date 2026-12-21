"""O40 and O41a in ENTERPRISE_PG: uploads and published artifact bytes live in PostgreSQL."""
from __future__ import annotations

import asyncio
import hashlib
import stat

import psycopg
import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import config
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.repos import production_uploads
from spoolwarden.plugins.print_management import artifact_snapshot, artifact_store as intake, dispatch, private_api
from test_enterprise_pg_artifact_store import _reserve, uploaders  # noqa: F401 - fixture
from test_print_management_uploads import _LINUX_INTAKE

DATA = b"; fixture\n; second line\n"  # the uploaded artifact
DIGEST = hashlib.sha256(DATA).hexdigest()  # its blob key


@pytest.fixture
def stored(uploaders, moved_pg):  # the file-mode fixture's logins first, then the database mode
    return uploaders


def _count(owner, table):
    with owner.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM production.{table}")
        return cur.fetchone()[0]


def _upload(proof, *, split=11):
    ident = _reserve(proof, DATA)
    intake.append(proof, ident, offset=0, data=DATA[:split])
    intake.append(proof, ident, offset=split, data=DATA[split:])
    return ident


def _open(pg_store):
    with pg_store["service"].write.task("production_dispatch") as tx:
        with intake.open_stored(tx, DIGEST, len(DATA)) as stream:
            return stream.read()


def _alter(owner, table, *, trigger=None):
    with owner.transaction(), owner.cursor() as cur:
        if trigger:
            cur.execute(f"ALTER TABLE production.{table} DISABLE TRIGGER {trigger}")
        cur.execute(f"UPDATE production.{table} SET data = set_byte(data, 0, get_byte(data, 0) # 1)")
        if trigger:
            cur.execute(f"ALTER TABLE production.{table} ENABLE TRIGGER {trigger}")


def _no_payload_files():
    production = config.paths().state / "production"
    assert not (production / "artifacts").exists()
    assert [p.name for p in (production / "quarantine").iterdir() if not p.name.startswith(".parser-slot-")] == []


@_LINUX_INTAKE
def test_pg_an_artifact_is_published_and_read_from_the_database(stored, pg_store):
    owner, alice, bob = stored
    ident = _upload(alice)
    reply = intake.finalize(alice, ident)
    assert reply["state"] == "finalized" and intake.finalize(alice, ident) == reply
    assert (_count(owner, "artifact_blob"), _count(owner, "artifact_chunk"), _count(owner, "upload_chunk")) == (1, 2, 0)
    _no_payload_files()
    assert _open(pg_store) == DATA
    with dispatch._open_artifact(DIGEST, len(DATA)) as stream:
        assert stream.read() == DATA
    response = private_api._download(alice, reply["artifact_id"])

    async def _body():
        return b"".join([block async for block in response.body_iterator])

    assert response.status_code == 200 and asyncio.run(_body()) == DATA
    assert private_api._download(bob, reply["artifact_id"]).status_code == 404
    with pg_store["service"].write.user(bob[0], expected_user_id=bob[1]) as (tx, _):
        assert production_uploads.blob_chunk(tx, DIGEST, 0) is None


@_LINUX_INTAKE
def test_pg_an_interrupted_chunk_write_leaves_nothing(stored, monkeypatch):
    owner, alice, _bob = stored
    ident = _reserve(alice, DATA)
    put = production_uploads.put_chunk

    def interrupted(*args):
        assert put(*args)
        raise RuntimeError("cut")

    monkeypatch.setattr(production_uploads, "put_chunk", interrupted)
    with pytest.raises(RuntimeError):
        intake.append(alice, ident, offset=0, data=DATA)
    assert _count(owner, "upload_chunk") == 0
    monkeypatch.setattr(production_uploads, "put_chunk", put)
    assert intake.append(alice, ident, offset=0, data=DATA)["offset"] == len(DATA)


@_LINUX_INTAKE
def test_pg_an_altered_upload_chunk_is_a_checksum_error(stored):
    owner, alice, _bob = stored
    ident = _upload(alice)
    _alter(owner, "upload_chunk")
    with pytest.raises(intake.PayloadDamaged):
        intake.finalize(alice, ident)
    assert _count(owner, "artifact_blob") == 0 and _count(owner, "artifact") == 0


@_LINUX_INTAKE
def test_pg_an_altered_blob_chunk_is_never_served(stored, pg_store):
    owner, alice, _bob = stored
    reply = intake.finalize(alice, _upload(alice))
    _alter(owner, "artifact_chunk", trigger="artifact_chunk_immutable")
    with pytest.raises(intake.PayloadDamaged):
        _open(pg_store)
    with pytest.raises(dispatch.ports.PreSendAborted):
        dispatch._open_artifact(DIGEST, len(DATA))
    assert private_api._download(alice, reply["artifact_id"]).status_code == 503
    with owner.transaction(), owner.cursor() as cur:
        held = artifact_snapshot.reconcile_restored_blobs(cur, config.paths().state / "production" / "artifacts")
    assert held == [(DIGEST, "digest_mismatch")]


@_LINUX_INTAKE
def test_pg_a_committed_artifact_stays_immutable(stored, pg_role_conn):
    owner, alice, _bob = stored
    intake.finalize(alice, _upload(alice))
    for statement in ("UPDATE production.artifact_chunk SET seq = seq", "DELETE FROM production.artifact_chunk",
                      "UPDATE production.artifact_blob SET chunk_count = chunk_count",
                      "DELETE FROM production.artifact_blob"):
        with pytest.raises(psycopg.errors.CheckViolation), owner.transaction(), owner.cursor() as cur:
            cur.execute(statement)
    service = pg_role_conn("sw_service_w", autocommit=True)
    for table in ("artifact_blob", "artifact_chunk", "upload_chunk"):
        for statement in (f"SELECT 1 FROM production.{table}", f"DELETE FROM production.{table}"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), service.cursor() as cur:
                cur.execute(statement)


@_LINUX_INTAKE
def test_pg_removing_the_upload_or_the_blob_removes_the_chunks(stored, monkeypatch):
    owner, alice, _bob = stored
    ident = _upload(alice)
    intake.cancel(alice, ident)
    assert _count(owner, "upload_chunk") == 0
    # published, not committed: cancelling leaves an orphan blob, which goes with its chunks
    ident = _upload(alice)
    monkeypatch.setattr(production_uploads, "commit", lambda *_args: None)
    with pytest.raises(intake.UploadError) as closed:
        intake.finalize(alice, ident)
    assert closed.value.status == 409 and _count(owner, "artifact_blob") == 1
    intake.cancel(alice, ident)
    assert [_count(owner, t) for t in ("artifact_blob", "artifact_chunk", "upload_chunk")] == [0, 0, 0]


@_LINUX_INTAKE
def test_pg_the_parser_scratch_keeps_its_file_mode(stored, monkeypatch):
    _owner, alice, _bob = stored
    modes = []
    inspect = intake.artifact_parser.inspect_file

    def recording(stream, filename):
        modes.append(stat.S_IMODE((config.paths().state / "production" / "quarantine" / str(ident)).stat().st_mode))
        return inspect(stream, filename)

    monkeypatch.setattr(intake.artifact_parser, "inspect_file", recording)
    ident = _upload(alice)
    intake.finalize(alice, ident)
    assert modes == [0o600]
    _no_payload_files()


@_LINUX_INTAKE
def test_the_file_mode_keeps_the_files_and_their_modes(uploaders):
    owner, alice, _bob = uploaders
    intake.finalize(alice, _upload(alice))
    obj = config.paths().state / "production" / "artifacts" / DIGEST
    assert obj.read_bytes() == DATA and stat.S_IMODE(obj.stat().st_mode) == 0o400
    assert _count(owner, "artifact_blob") == 0 and _count(owner, "upload_chunk") == 0


def test_pg_an_unreachable_database_is_not_a_missing_artifact(moved_unreachable, monkeypatch, tmp_path):
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(private_api.service, "require_capability", lambda *_a, **_kw: None)
    with pytest.raises(StoreUnavailable):
        private_api._download((b"token", "user"), "00000000-0000-0000-0000-000000000001")
    with pytest.raises(dispatch.ports.PreSendAborted):
        dispatch._open_artifact(DIGEST, len(DATA))
    assert not (tmp_path / "state" / "production" / "artifacts").exists()

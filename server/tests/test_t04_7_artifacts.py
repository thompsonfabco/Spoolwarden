"""O40 and O41a in ENTERPRISE_PG: uploads and published artifact bytes live in PostgreSQL."""
from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import subprocess
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import config
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.repos import production_uploads
from spoolwarden.events import sqlite_backend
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


class _Killed(BaseException):
    """The Hub process ending where nothing can catch it."""


def _refuse_large(monkeypatch):
    real = intake.artifact_parser.inspect_file

    def inspect(stream, filename):
        if os.fstat(stream.fileno()).st_size > len(DATA):
            raise intake.artifact_parser.InspectionTooLarge("artifact inspection time limit")
        return real(stream, filename)

    monkeypatch.setattr(intake.artifact_parser, "inspect_file", inspect)


def _scratch_files():
    folder = config.paths().state / "production" / "quarantine"
    return [p.name for p in folder.iterdir() if not p.name.startswith(".parser-slot-")]


@_LINUX_INTAKE
@pytest.mark.parametrize("killed", [False, True], ids=["answered", "killed-before-clean-up"])
@pytest.mark.parametrize("mode", ["files", "database"])
def test_a_file_too_large_to_check_gives_its_place_back(mode, killed, uploaders, monkeypatch, request):
    owner, alice, _bob = uploaders
    if mode == "database":
        request.getfixturevalue("moved_pg")
    _refuse_large(monkeypatch)
    large = DATA + b"; one line more\n"

    def cut(*_args, **_kwargs):
        raise _Killed

    for _ in range(5):  # One more than the four places an owner has.
        ident = _reserve(alice, large)
        intake.append(alice, ident, offset=0, data=large)
        with monkeypatch.context() as patch:
            if killed:
                patch.setattr(intake, "_discard" if mode == "database" else "_reap_one", cut)
            with pytest.raises(_Killed if killed else intake.UploadError) as refused:
                intake.finalize(alice, ident)
        if not killed:
            assert (refused.value.status, refused.value.code) == (422, "inspection_too_large")
            assert _scratch_files() == []
    assert intake.finalize(alice, _upload(alice))["state"] == "finalized"  # The next upload sweeps what was left.
    assert _scratch_files() == []
    assert owner.execute("SELECT count(*) FROM production.upload_session WHERE state IN ('open','verified')"
                         ).fetchone() == (0,)
    assert _count(owner, "upload_chunk") == 0


def test_the_publish_time_grows_with_size_up_to_its_ceiling():
    mib = 1024 * 1024  # Bytes in one MiB.
    seconds = [intake._publish_seconds(size) for size in (1, 2 * mib, 2 * mib + 1, 90_000_000, 512 * mib)]
    assert seconds == [6, 6, 7, 48, 261]
    assert intake._publish_seconds(4096 * mib) == 300


@_LINUX_INTAKE
def test_pg_only_the_publish_transaction_has_the_longer_time(stored, pg_store, monkeypatch):
    _owner, alice, _bob = stored
    publish = production_uploads.publish
    seen = []  # (backend, statement_timeout) in force when the publish statement was sent.
    monkeypatch.setattr(intake, "_PUBLISH_BYTES_PER_SECOND", 4)  # So that this small file's size shows in its time.

    def limit(tx):
        tx.cur.execute("SELECT pg_backend_pid(), current_setting('statement_timeout')")
        return tx.cur.fetchone()

    def watched(tx, *args):
        cur = tx.cur

        def execute(statement, params=None):
            if "production_upload_publish" in statement:
                seen.append(limit(tx))
            return cur.execute(statement, params)

        return publish(SimpleNamespace(cur=SimpleNamespace(execute=execute, fetchone=cur.fetchone)), *args)

    monkeypatch.setattr(production_uploads, "publish", watched)
    assert intake.finalize(alice, _upload(alice))["state"] == "finalized"
    [(backend, during)] = seen
    assert during == "11s"  # 5 and one for each 4 of the file's 24 bytes; 6 if the size were not looked at.
    for _ in range(32):  # The pool hands its connections out in turn.
        with pg_store["service"].write.task("production_artifact_seal") as tx:
            after = limit(tx)
        if after[0] == backend:
            break
    assert after == (backend, "5s")


@_LINUX_INTAKE
def test_pg_a_save_out_of_time_says_so_and_the_file_can_be_sent_again(stored, monkeypatch):
    _owner, alice, _bob = stored
    publish = production_uploads.publish

    def slow(tx, upload_id, _seconds):
        tx.cur.execute("SELECT set_config('statement_timeout', '1s', true)")
        tx.cur.execute("SELECT pg_sleep(3)")

    ident = _upload(alice)
    with monkeypatch.context() as patch:
        patch.setattr(production_uploads, "publish", slow)
        with pytest.raises(intake.UploadError) as refused:
            intake.finalize(alice, ident)
    assert (refused.value.status, refused.value.code) == (503, "storage_unavailable")
    assert refused.value.message == intake._PUBLISH_LATE
    assert production_uploads.publish is publish
    assert intake.finalize(alice, ident)["state"] == "finalized"


@contextmanager
def _held_at(monkeypatch, target, name, work):
    """`work` runs in a second thread and stands still after its first `target.name` call, its transaction open."""
    reached, go, done = threading.Event(), threading.Event(), []
    real = getattr(target, name)

    def paused(*args):
        outcome = real(*args)
        if not reached.is_set():
            reached.set()
            go.wait(20)
        return outcome

    monkeypatch.setattr(target, name, paused)
    thread = threading.Thread(target=lambda: done.append(work()))
    thread.start()
    try:
        assert reached.wait(20)
        yield
        assert thread.is_alive()  # What ran meanwhile did not wait for it to end.
    finally:
        go.set()
        thread.join(60)
    assert [reply["state"] for reply in done] == ["finalized"]


@_LINUX_INTAKE
@pytest.mark.parametrize("mode, phase", [("files", "checked"), ("files", "published"),
                                         ("database", "copied"), ("database", "published")])
def test_a_new_upload_never_waits_for_a_file_in_work(mode, phase, uploaders, monkeypatch, request):
    _owner, alice, bob = uploaders
    if mode == "database":
        request.getfixturevalue("moved_pg")
    target, name = {("files", "checked"): (intake.artifact_parser, "inspect_file"),
                    ("files", "published"): (intake, "_publish"),
                    ("database", "copied"): (production_uploads, "read_chunk"),
                    ("database", "published"): (production_uploads, "publish")}[mode, phase]
    ident = _upload(alice)
    with _held_at(monkeypatch, target, name, lambda: intake.finalize(alice, ident)):
        for sender in (alice, bob):
            assert _reserve(sender, DATA)


def _leftover(proof, mode, monkeypatch):
    """A cancelled upload whose clean-up never ran."""
    ident = _upload(proof)
    with monkeypatch.context() as patch:
        patch.setattr(intake, "_discard" if mode == "database" else "_reap_one", lambda *_a, **_kw: None)
        intake.cancel(proof, ident)
    if mode == "database":
        (intake._scratch_dir() / str(ident)).touch()  # As a finalize that ended without clean-up leaves it.
    return ident


@_LINUX_INTAKE
@pytest.mark.parametrize("held", ["row", "scratch", "blob"])
@pytest.mark.parametrize("mode", ["files", "database"])
def test_a_held_upload_is_swept_after_it_is_free(mode, held, uploaders, monkeypatch, request):
    owner, alice, bob = uploaders
    if mode == "database":
        request.getfixturevalue("moved_pg")
    ident = _leftover(alice, mode, monkeypatch)
    claim = production_uploads.claim

    def patient(tx, upload_id):  # With the caller ready to wait this long, any wait ends in the statement's time limit.
        tx.cur.execute("SET LOCAL lock_timeout = '60s'")
        return claim(tx, upload_id)

    monkeypatch.setattr(production_uploads, "claim", patient)
    advisory = "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))"
    statement, value = {"row": ("SELECT 1 FROM production.upload_session WHERE upload_id=%s FOR UPDATE", ident),
                        "scratch": (advisory, f"production:scratch:{ident}"),
                        "blob": (advisory, f"production:blob:{DIGEST}")}[held]
    with owner.transaction(), owner.cursor() as cur:
        cur.execute(statement, (value,))
        _reserve(bob, DATA)
        assert str(ident) in _scratch_files()
        if mode == "database":
            assert _count(owner, "upload_chunk") == 2
    _reserve(bob, DATA)
    assert str(ident) not in _scratch_files()
    assert _count(owner, "upload_chunk") == 0


# A process of its own that holds the file lock until its input ends.
_HOLD_LOCK = ("import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600); "
              "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); sys.stdin.read()")


@_LINUX_INTAKE
def test_a_backup_in_another_process_does_not_delay_new_uploads(uploaders, monkeypatch):
    _owner, alice, bob = uploaders
    ident = _leftover(alice, "files", monkeypatch)
    state = config.paths().state
    holder = subprocess.Popen([sys.executable, "-c", _HOLD_LOCK, str(state / "production" / ".artifact-snapshot.lock")],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == "held\n"
        with artifact_snapshot.snapshot_lock(state, wait=False) as held:
            assert held is False
        made = []  # the upload reserved while the lock is held
        upload = threading.Thread(target=lambda: made.append(_reserve(bob, DATA)), daemon=True)
        upload.start()
        upload.join(20)
        assert made and str(ident) in _scratch_files()
    finally:
        holder.stdin.close()
        holder.wait(20)
        holder.stdout.close()
    _reserve(bob, DATA)
    assert str(ident) not in _scratch_files()


@_LINUX_INTAKE
def test_pg_only_the_seal_task_claims_an_upload_and_a_missing_one_is_free(stored, pg_store):
    _owner, alice, _bob = stored
    ident = _upload(alice)
    for task, free in (("production_artifact_seal", True), ("production_dispatch", False)):
        with pg_store["service"].write.task(task) as tx:
            assert [production_uploads.claim(tx, ident), production_uploads.claim(tx, uuid4())] == [free, free]


@pytest.mark.skipif(sys.platform != "linux", reason="flock")
def test_a_lock_that_is_not_waited_for_leaves_no_descriptor(tmp_path, monkeypatch):
    path = tmp_path / ".lock"
    second = sqlite_backend._FileLock(path, needed=True, wait=False)
    opened, real = [], second._open  # the descriptors the refused lock opened
    monkeypatch.setattr(second, "_open", lambda flags: opened.append(real(flags)) or opened[-1])
    with sqlite_backend._FileLock(path, needed=True):
        with pytest.raises(BlockingIOError):
            second.__enter__()
        assert second.fd is None
        with pytest.raises(OSError):
            os.fstat(opened[-1])


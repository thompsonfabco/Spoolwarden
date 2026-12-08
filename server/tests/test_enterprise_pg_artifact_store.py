"""Real upload reservations, scoped verifier roles, crash replay, quota and immutable publication."""
import hashlib
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest

from spoolwarden import config
from spoolwarden.backup import policy as backup_policy
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store.repos import production_uploads
from spoolwarden.plugins.print_management import artifact_store as intake
from test_print_management_ownership import _login
from test_print_management_uploads import _LINUX_INTAKE


@pytest.fixture
def uploaders(pg_store, pg_role_conn, monkeypatch, tmp_path):
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        alice, a = _login(cur, "upload-first", "operator")
        bob, b = _login(cur, "upload-second", "operator")
    monkeypatch.setenv("FK_STATE",str(tmp_path/"state"))
    config.save({"modules":{"enterprise":True,"server":True,"print_management":True}})
    return owner,(hashlib.sha256(a.encode()).digest(),alice),(hashlib.sha256(b.encode()).digest(),bob)


def _reserve(proof, data):
    result = intake.create(proof, size=len(data), sha256=hashlib.sha256(data).hexdigest(), filename="fixture.gcode")
    return UUID(result["upload_id"])


@_LINUX_INTAKE
def test_artifact_offset_quota_and_cancel(uploaders, pg_store):
    _,alice,bob = uploaders
    data = b"; fixture\n"
    ids = [_reserve(alice,data) for _ in range(4)]
    with pytest.raises(intake.UploadError) as denied:
        _reserve(alice,data)
    assert denied.value.status == 429
    foreign = _reserve(bob,data)
    for ident in (foreign,uuid4()):
        with pytest.raises(intake.UploadError) as hidden:
            intake.append(alice,ident,offset=0,data=data)
        assert hidden.value.status == 404
    ident = ids[0]
    with pg_store["service"].write.user(alice[0],expected_user_id=alice[1]) as (tx,_):
        assert production_uploads.commit(tx,ident) is None
        assert not production_uploads.attest(tx,ident,hashlib.sha256(data).hexdigest(),None,None)
    quarantine = config.paths().state/"production"/"quarantine"
    # Simulate a power loss after fsync and before the DB transaction committed its offset.
    (quarantine/str(ident)).write_bytes(b"uncommitted suffix")
    def competing():
        try:
            return intake.append(alice,ident,offset=0,data=data)["offset"]
        except intake.UploadError as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [f.result(timeout=20) for f in [pool.submit(competing),pool.submit(competing)]]
    assert set(results) == {len(data),"offset_conflict"}
    assert (quarantine/str(ident)).read_bytes() == data
    assert intake.cancel(alice,ident)["state"] == "cancelled"
    assert not (quarantine/str(ident)).exists()
    owner = uploaders[0]
    owner.execute("UPDATE production.upload_session SET expires_at=now()-interval '1 day' WHERE upload_id=%s",(ident,))
    assert _reserve(alice,data)
    assert owner.execute("SELECT 1 FROM production.upload_session WHERE upload_id=%s",(ident,)).fetchone() is None
    assert backup_policy._excluded("var/lib/filament-kit", "production/quarantine/" + str(ident))
    assert not backup_policy._excluded("var/lib/filament-kit", "production/artifacts/" + "0"*64)


@_LINUX_INTAKE
def test_verified_object_replay_and_orphan_cleanup(uploaders, pg_store, monkeypatch):
    owner,alice,bob = uploaders
    data = b"; inert fixture\n"
    digest = hashlib.sha256(data).hexdigest()
    ident = _reserve(alice,data)
    intake.append(alice,ident,offset=0,data=data)
    root = config.paths().state/"production"
    scratch, blob = root/"quarantine"/str(ident), root/"artifacts"/digest
    def unavailable(*args):
        raise intake.artifact_parser.ParserUnavailable("test sandbox outage")
    with monkeypatch.context() as outage:
        outage.setattr(intake.artifact_parser, "inspect_file", unavailable)
        with pytest.raises(intake.UploadError) as temporary:
            intake.finalize(alice,ident)
        assert temporary.value.status == 503
        assert scratch.read_bytes() == data
        assert owner.execute("SELECT state FROM production.upload_session WHERE upload_id=%s",(ident,)).fetchone() == ("open",)
    real_commit = production_uploads.commit
    with monkeypatch.context() as fault:
        def interrupted(*args):
            raise OSError("injected lost transaction")
        fault.setattr(production_uploads,"commit",interrupted)
        with pytest.raises(OSError):
            intake.finalize(alice,ident)
    assert os.path.samefile(scratch,blob)
    assert owner.execute("SELECT count(*) FROM production.artifact").fetchone() == (0,)
    result = intake.finalize(alice,ident)
    assert result == intake.finalize(alice,ident)
    assert result["disposition"] == "validated" and blob.read_bytes() == data
    assert not scratch.exists() and not blob.stat().st_mode & 0o222
    other = _reserve(bob,data)
    with pg_store["service"].write.user(bob[0],expected_user_id=bob[1]) as (tx,_):
        assert real_commit(tx,other) is None
    intake.append(bob,other,offset=0,data=data)
    duplicate = intake.finalize(bob,other)
    assert duplicate["artifact_id"] != result["artifact_id"]
    assert len(list(blob.parent.iterdir())) == 1
    refused = _reserve(alice,b"bad")
    intake.append(alice,refused,offset=0,data=b"xyz")
    with pytest.raises(intake.UploadError) as invalid:
        intake.finalize(alice,refused)
    assert invalid.value.status == 422 and not (root/"quarantine"/str(refused)).exists()
    # A linked object that never obtained an authorized DB reference can be removed once its reservation expires.
    pending = b"; orphan\n"
    lost = _reserve(alice,pending)
    intake.append(alice,lost,offset=0,data=pending)
    with monkeypatch.context() as fault:
        fault.setattr(production_uploads,"commit",interrupted)
        with pytest.raises(OSError):
            intake.finalize(alice,lost)
    other_pending = _reserve(bob,pending)
    owner.execute("UPDATE production.upload_session SET expires_at=now()-interval '1 day' WHERE upload_id=%s",(lost,))
    lost_blob = blob.parent/hashlib.sha256(pending).hexdigest()
    assert lost_blob.exists()
    _reserve(bob,b"still pending")
    assert lost_blob.exists()
    intake.cancel(bob,other_pending)
    from spoolwarden.core.maintenance import configured_tasks
    cleanup = configured_tasks(config.load()).get("print_management.upload_cleanup")
    cleanup.run()
    assert not lost_blob.exists() and not (root/"quarantine"/str(lost)).exists()
    assert blob.read_bytes() == data


@pytest.mark.skipif(sys.platform != "linux", reason="Linux shared filesystem parser slots")
def test_parser_capacity_and_duplicate_exclusion_across_processes(tmp_path):
    # A sibling Hub process holds its own four descriptors. Other processes must see its capacity claims.
    files = [tmp_path / str(i) for i in range(5)]
    for path in files:
        path.write_bytes(b"; fixture")
    child = """
from contextlib import ExitStack
from pathlib import Path
import sys
from spoolwarden.plugins.print_management.artifact_store import _inspection_slot
root=Path(sys.argv[1])
with ExitStack() as stack:
    for i in range(4):
        source=stack.enter_context((root/str(i)).open('rb'))
        stack.enter_context(_inspection_slot(source,root))
    print('ready',flush=True)
    sys.stdin.buffer.read(1)
"""
    with subprocess.Popen([sys.executable,"-c",child,str(tmp_path)],stdin=subprocess.PIPE,stdout=subprocess.PIPE) as proc:
        try:
            import select
            assert select.select([proc.stdout],[],[],10)[0] and proc.stdout.readline() == b"ready\n"
            for path,code in ((files[0],"inspection_in_progress"),(files[4],"inspection_busy")):
                with path.open("rb") as stream, pytest.raises(intake.UploadError) as refused:
                    with intake._inspection_slot(stream,tmp_path):
                        pytest.fail("cross-process inspection oversubscribed")
                assert refused.value.code == code
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)
    with files[0].open("rb") as stream, intake._inspection_slot(stream,tmp_path):
        assert stream.read() == b"; fixture"

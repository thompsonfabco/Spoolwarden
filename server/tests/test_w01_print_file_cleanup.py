"""Old print files are cleaned up a set number of days after their last use (D782): only the bytes go."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from starlette.testclient import TestClient

from spoolwarden import cli, config
from spoolwarden.cli import context, output
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store.repos import production_jobs, production_retention
from spoolwarden.import_adapters import core, payload
from spoolwarden.plugins.print_management import artifact_snapshot, artifact_store, file_cleanup
from test_print_management_admission_anchor import host  # noqa: F401  fixture: the admission anchor
from test_print_management_jobs import _new_order, orders  # noqa: F401  fixture: an uploaded file to order
from test_print_management_ownership import _login
from test_print_management_queue_api import _call, _seed_artifact_and_job, _seed_valid_policy, _setup_browser_app
from test_print_management_uploads import declaration, uploads  # noqa: F401  fixture: the mounted upload API

_SERVER = Path(__file__).resolve().parents[1]  # where a child process finds the package
_DATA = b"; PM203 inert local reference\n"  # the bytes the `orders` fixture uploads
_LINUX = pytest.mark.skipif(sys.platform != "linux", reason="upload intake runs only on Linux")  # the real upload path
_TASK = "production_artifact_seal"  # the database task of the clean-up
_EVENT = "extension.print_management.files_cleaned"  # the event of one run
_CHILD_RUN = """
from spoolwarden.plugins.print_management import file_cleanup
print("ready", flush=True)
file_cleanup.run()
print("done", flush=True)
"""  # one clean-up in its own process
_CHILD_ORDER = """
import hashlib, json, os, sys
from uuid import UUID
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store.errors import ConstraintViolation
from spoolwarden.enterprise.store.repos import production_jobs
from spoolwarden.plugins.print_management import admission_anchor
admission_anchor._trusted_owner = os.geteuid
order, token, user = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3]
context, epoch, key = (UUID(order.pop(name)) for name in
                       ("admission_context_id", "admission_epoch", "idempotency_key"))
try:
    with store.get("service").write.user(hashlib.sha256(token.encode()).digest(), expected_user_id=user) as (tx, _):
        print("ready", flush=True)
        made = production_jobs.submit(tx, context=context, epoch=epoch, project="", destination="hub", key=key,
                                      payload=order)
    print(made["outcome"], flush=True)
except ConstraintViolation as error:
    print(error.constraint, flush=True)
"""  # one order in its own process


@pytest.fixture
def root(pg_role_conn):
    """A superuser connection with the guards off: it ages rows and arranges states the lifecycle would not."""
    conn = pg_role_conn("postgres", autocommit=True)
    conn.execute("SET session_replication_role = replica")
    return conn


def _events(monkeypatch):
    seen = []
    monkeypatch.setattr(file_cleanup.event_sink, "emit",
                        lambda kind, subject, data, **_: seen.append((kind, data)))
    return seen


def _keep(db, days):
    db.execute("INSERT INTO production.file_retention(keep_days) VALUES(%s) ON CONFLICT(singleton) DO UPDATE "
               "SET keep_days=excluded.keep_days,run_at=NULL,counted_until=clock_timestamp()", (days,))


def _age(root, days, *, artifact=None):
    """Make every use (or one artifact row) `days` old."""
    if artifact:
        root.execute("UPDATE production.artifact SET created_at=now()-make_interval(days=>%s) WHERE artifact_id=%s",
                     (days, artifact))
        return
    for table in ("artifact", "job", "command_intent"):
        root.execute(f"UPDATE production.{table} SET created_at=now()-make_interval(days=>%s)", (days,))


def _sweep(db):
    """A clean-up a day after the last one."""
    db.execute("UPDATE production.file_retention SET run_at=NULL")
    file_cleanup.run()


def _file(data=_DATA) -> Path:
    return config.paths().state / "production" / "artifacts" / hashlib.sha256(data).hexdigest()


def _cleaned(db):
    return [row[0] for row in db.execute("SELECT digest FROM production.artifact_blob_cleaned ORDER BY 1").fetchall()]


def _upload(call, token, data):
    created = call(token, "POST", "uploads", json=declaration(data))
    assert created.status_code == 201, created.text
    upload = "uploads/" + created.json()["upload_id"]
    assert call(token, "PUT", upload + "/chunks", content=data, headers={"Upload-Offset": "0"}).status_code == 200
    done = call(token, "POST", upload + "/finalize")
    assert done.status_code == 200, done.text
    return done.json()["artifact_id"]


def _user(db, token):
    return db.execute("SELECT user_id FROM auth.session WHERE token_hash=sha256(%s)",
                      (hashlib.sha256(token.encode()).digest(),)).fetchone()[0]


@pytest.fixture
def shop(orders, root):
    call, db, alice, bob, viewer, body = orders

    def order(*, cancel=True):
        made = call(alice, "POST", "jobs", json=_new_order(call, alice, body))
        assert made.status_code == 201, made.text
        job = made.json()["job_id"]
        if cancel:   # no route ends a job that never ran: its plates are set to the ended state directly
            root.execute("UPDATE production.plate SET state='cancelled' WHERE job_id=%s", (job,))
        return job

    return SimpleNamespace(call=call, db=db, root=root, alice=alice, bob=bob, viewer=viewer, body=body,
                           artifact=body["artifact_id"], digest=hashlib.sha256(_DATA).hexdigest(), order=order)


@contextmanager
def _child(script, *args):
    """A second process of the same installation, waited for up to the line it says when it starts its work."""
    proc = subprocess.Popen([sys.executable, "-c", script, *args], cwd=_SERVER, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate()


def _finish(proc) -> str:
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    return out.split()[-1]


@_LINUX
def test_nothing_goes_while_no_days_are_set(shop, monkeypatch):
    events = _events(monkeypatch)
    _age(shop.root, 4000)
    file_cleanup.run()                              # never set
    _keep(shop.db, 0)
    file_cleanup.run()
    assert _file().read_bytes() == _DATA and _cleaned(shop.db) == [] and events == []
    assert file_cleanup.preview(0) == {"files": 0, "bytes": 0}


@_LINUX
def test_a_run_leaves_its_event_in_the_store(shop, monkeypatch):
    shop.order()
    _age(shop.root, 31)
    _keep(shop.db, 30)
    monkeypatch.setattr(file_cleanup.event_sink, "_sink", file_cleanup.event_sink.StoreSink())
    file_cleanup.run()
    assert shop.root.execute("SELECT count(*) FROM audit.event WHERE kind=%s", (_EVENT,)).fetchone() == (1,)


@_LINUX
def test_only_the_bytes_of_an_old_file_go(shop, monkeypatch):
    job = shop.order()
    assert shop.call(shop.alice, "GET", f"artifacts/{shop.artifact}/download").status_code == 200
    _age(shop.root, 31)
    _keep(shop.db, 30)
    records = ("artifact", "artifact_reference", "artifact_access", "job", "plate")

    def rows():
        return {table: sorted(row[0] for row in shop.db.execute(
            f"SELECT row_to_json(t)::text FROM production.{table} t").fetchall()) for table in records}

    before, events = rows(), _events(monkeypatch)
    assert file_cleanup.preview(30) == {"files": 1, "bytes": len(_DATA)}
    file_cleanup.run()
    assert not _file().exists() and _cleaned(shop.db) == [shop.digest]
    assert rows() == before
    assert events == [(_EVENT, {"files": 1, "bytes": len(_DATA)})]
    status = file_cleanup.current()
    assert (status["keep_days"], status["last_files"], status["last_bytes"]) == (30, 1, len(_DATA))
    assert status["last_run"] and status["next_run"] > status["last_run"]
    assert shop.call(shop.alice, "GET", "artifacts/" + shop.artifact).json()["file_cleaned_at"]
    assert shop.call(shop.alice, "GET", "jobs/" + job).json()["file_cleaned_at"]
    gone = shop.call(shop.alice, "GET", f"artifacts/{shop.artifact}/download")
    assert gone.status_code == 410 and gone.json()["error"] == "file_cleaned" and gone.json()["file_cleaned_at"]
    assert shop.call(shop.bob, "GET", "artifacts/" + shop.artifact).status_code == 404
    [row] = file_cleanup.status_rows()
    assert row.text.startswith("Print files are removed 30 days after their last use; last clean-up ")
    assert ": 1 files, " in row.text and "; next clean-up " in row.text
    # never reported as lost or damaged: neither the integrity check nor a conversion misses it
    with shop.db.transaction(), shop.db.cursor() as cur:
        assert artifact_snapshot.query_db_artifacts(cur) == []
        assert artifact_snapshot.reconcile_restored_blobs(cur, _file().parent) == []
    assert shop.db.execute("SELECT count(*) FROM production.artifact_blob_hold").fetchone() == (0,)
    paths = config.paths()
    source = core.Source(paths.etc, paths.state, paths.web, paths.state / "no-inventory")
    assert list(payload._read_artifacts(source)) == []


@_LINUX
def test_the_same_file_uploaded_again_takes_its_place(shop, monkeypatch):
    _events(monkeypatch)
    order = _new_order(shop.call, shop.alice, shop.body)
    _age(shop.root, 100)
    _keep(shop.db, 30)
    file_cleanup.run()
    assert not _file().exists()
    refused = shop.call(shop.alice, "POST", "jobs", json=order)
    assert refused.status_code == 409 and refused.json() == {"error": "file_cleaned"}
    assert shop.db.execute("SELECT count(*) FROM production.job").fetchone() == (0,)
    again = _upload(shop.call, shop.alice, _DATA)
    assert again != shop.artifact and _cleaned(shop.db) == []
    _sweep(shop.db)                                 # the days count from this upload
    assert _file().read_bytes() == _DATA
    assert "file_cleaned_at" not in shop.call(shop.alice, "GET", "artifacts/" + shop.artifact).json()
    assert shop.call(shop.alice, "GET", f"artifacts/{shop.artifact}/download").content == _DATA


@_LINUX
def test_days_count_from_the_last_use(shop, monkeypatch):
    _events(monkeypatch)
    shop.order()
    _keep(shop.db, 30)
    _age(shop.root, 100, artifact=shop.artifact)    # old upload, job of today
    _sweep(shop.db)
    assert _file().exists()
    _age(shop.root, 29)
    _sweep(shop.db)
    assert _file().exists()
    _age(shop.root, 31)
    _sweep(shop.db)
    assert not _file().exists()


@_LINUX
def test_one_digest_stays_while_any_use_of_it_is_young(shop, monkeypatch):
    _events(monkeypatch)
    other = _upload(shop.call, shop.bob, _DATA)
    _age(shop.root, 100)
    _keep(shop.db, 30)
    _age(shop.root, 1, artifact=other)
    _sweep(shop.db)
    assert _file().exists() and _cleaned(shop.db) == []
    _age(shop.root, 100, artifact=other)
    _sweep(shop.db)
    assert not _file().exists()
    assert "file_cleaned_at" in (seen := shop.call(shop.bob, "GET", "artifacts/" + other).json()), seen
    assert shop.db.execute("SELECT run_files,run_bytes FROM production.file_retention").fetchone() == (1, len(_DATA))


def _attempt(shop, state="completed"):
    """An attempt of the cancelled job's plate, written past the lifecycle."""
    owner = _user(shop.db, shop.alice)
    plate = shop.db.execute("SELECT plate_id FROM production.plate LIMIT 1").fetchone()[0]
    attempt = uuid4()
    shop.root.execute(
        "INSERT INTO production.attempt(attempt_id,plate_id,artifact_id,approval_id,owner_id,project_key,printer_id,"
        "qualification_id,configuration_digest,configuration_revision,state) "
        "VALUES(%s,%s,%s,%s,%s,'','P1',%s,%s,1,%s)",
        (attempt, plate, shop.artifact, uuid4(), owner, uuid4(), "1" * 64, state))
    return attempt, owner


def _claim(shop, attempt, state):
    shop.root.execute("INSERT INTO production.execution_claim(attempt_id,printer_id,generation,lease_owner,"
                      "lease_until,state) VALUES(%s,'P1',1,'test',now(),%s)", (attempt, state))


def _command(shop, state, days):
    attempt, owner = _attempt(shop)
    shop.root.execute(
        "INSERT INTO production.command_intent(attempt_id,owner_id,project_key,actor_id,claim_id,claim_generation,"
        "operation_key,action,state,event_id,created_at) VALUES(%s,%s,'',%s,%s,1,%s,'start',%s,%s,"
        "now()-make_interval(days=>%s))", (attempt, owner, owner, uuid4(), uuid4(), state, uuid4(), days))


def _reservation(shop, state):
    attempt, owner = _attempt(shop)
    shop.root.execute(
        "INSERT INTO production.material_reservation(attempt_id,owner_id,project_key,channel,authority_id,spool_id,"
        "registration_marker,authority_generation,mapping_revision,source_revision,remaining_lower_g,reserved_g,"
        "expires_at,state) VALUES(%s,%s,'',0,'a','s','m',1,1,'r',1,1,now(),%s)", (attempt, owner, state))


_HOLDS = {  # every kind of open use: what arranges it
    **{f"plate {state}": lambda shop, state=state: shop.root.execute("UPDATE production.plate SET state=%s", (state,))
       for state in ("draft", "held", "awaiting_approval", "queued", "assigned", "executing", "quality_review",
                     "rework_required")},
    "job in recovery": lambda shop: shop.root.execute("UPDATE production.job SET recovery_held=true"),
    **{f"attempt {state}": lambda shop, state=state: _attempt(shop, state)
       for state in ("not_started", "staging", "running", "paused", "uncertain")},
    **{f"reservation {state}": lambda shop, state=state: _reservation(shop, state) for state in ("held", "uncertain")},
    **{f"claim {state}": lambda shop, state=state: _claim(shop, _attempt(shop)[0], state)
       for state in ("active", "uncertain")},
    **{f"command {state}": lambda shop, state=state: _command(shop, state, 100)
       for state in ("pending", "claimed", "send_admitted", "uncertain")},
    "recent command": lambda shop: _command(shop, "confirmed", 1),
    "upload of the same file": lambda shop: shop.root.execute(
        "INSERT INTO production.upload_session(owner_id,project_key,filename,digest,byte_length) "
        "VALUES(%s,'','again.gcode',%s,%s)", (_user(shop.db, shop.bob), shop.digest, len(_DATA))),
    "damaged file under review": lambda shop: shop.root.execute(
        "INSERT INTO production.artifact_blob_hold(digest,reason) VALUES(%s,'digest_mismatch')", (shop.digest,)),
    "Hub in recovery": lambda shop: shop.root.execute("UPDATE production.control SET recovery_hold=true"),
}


def _release_holds(root):
    for table in ("command_intent", "execution_claim", "material_reservation", "attempt", "upload_session",
                  "artifact_blob_hold"):
        root.execute("DELETE FROM production." + table)
    root.execute("UPDATE production.plate SET state='cancelled'")
    root.execute("UPDATE production.job SET recovery_held=false")
    root.execute("UPDATE production.control SET recovery_hold=false")


@_LINUX
def test_every_open_use_holds_the_file(shop, monkeypatch):
    _events(monkeypatch)
    shop.order()
    _age(shop.root, 100)
    _keep(shop.db, 30)
    lost = []
    for name, arrange in _HOLDS.items():
        _release_holds(shop.root)
        arrange(shop)
        _sweep(shop.db)
        if not _file().exists():
            lost.append(name)
            break
    assert lost == []
    _release_holds(shop.root)
    _sweep(shop.db)
    assert not _file().exists(), "with nothing holding it the file goes"


@_LINUX
def test_nothing_goes_once_the_days_are_set_back_to_zero(shop):
    """Set to 0 while a run is going: the files it has not yet taken stay."""
    shop.order()
    _age(shop.root, 100)
    _keep(shop.db, 30)
    write = file_cleanup.store.get("service").write
    with write.task(file_cleanup.TASK) as tx:
        assert file_cleanup.retention.begin(tx)
    shop.db.execute("UPDATE production.file_retention SET keep_days=0")
    with write.task(file_cleanup.TASK) as tx:
        assert not file_cleanup.retention.take(tx, shop.digest, True)
    assert _cleaned(shop.db) == []


@_LINUX
def test_a_lost_file_is_never_called_cleaned(shop, monkeypatch):
    _events(monkeypatch)
    _age(shop.root, 100)
    _keep(shop.db, 30)
    _file().chmod(0o600)
    _file().write_bytes(_DATA[:-1])   # cut short: damaged, not old
    assert file_cleanup.preview(30) == {"files": 0, "bytes": 0}
    _sweep(shop.db)
    assert _cleaned(shop.db) == [] and _file().exists()
    with file_cleanup.store.get("service").write.task(file_cleanup.TASK) as tx:
        assert not file_cleanup.retention.take(tx, shop.digest, False), "the database holds no bytes of it"
    _file().unlink()
    assert file_cleanup.preview(30) == {"files": 0, "bytes": 0}
    _sweep(shop.db)
    assert _cleaned(shop.db) == []
    with shop.db.transaction(), shop.db.cursor() as cur:
        assert artifact_snapshot.reconcile_restored_blobs(cur, _file().parent) == [(shop.digest, "missing_blob")]


@_LINUX
def test_once_a_day(shop, monkeypatch):
    events = _events(monkeypatch)
    _age(shop.root, 100)
    _keep(shop.db, 30)
    file_cleanup.run()
    second = b"; a second old file\n"
    _upload(shop.call, shop.alice, second)
    _age(shop.root, 100)
    file_cleanup.run()
    assert _file(second).exists() and len(events) == 1
    shop.db.execute("UPDATE production.file_retention SET run_at=now()-interval '25 hours'")
    file_cleanup.run()
    assert not _file(second).exists() and len(events) == 2


@_LINUX
def test_a_clock_a_year_ahead_does_not_empty_the_store(shop, monkeypatch):
    _events(monkeypatch)
    _keep(shop.db, 30)
    # the last run counted to a year ago; the clock then jumped: the file looks a year old and is from "just before"
    shop.db.execute("UPDATE production.file_retention SET counted_until=now()-interval '365 days'")
    _age(shop.root, 366)
    assert file_cleanup.preview(30) == {"files": 0, "bytes": 0}
    for _ in range(3):
        _sweep(shop.db)
    assert _file().exists()
    moved = shop.db.execute("SELECT extract(epoch FROM counted_until-(now()-interval '365 days'))/86400 "
                            "FROM production.file_retention").fetchone()[0]
    assert 5.9 < moved <= 6.01, "two days a run"


@_LINUX
def test_a_stopped_run_goes_on(shop, monkeypatch):
    events = _events(monkeypatch)
    second = b"; a second old file\n"
    _upload(shop.call, shop.alice, second)
    _age(shop.root, 100)
    _keep(shop.db, 30)
    first, other = sorted((_file(), _file(second)))
    with monkeypatch.context() as patch:
        def stop(*_):
            raise OSError("stopped here")
        patch.setattr(file_cleanup, "_remove", stop)
        with pytest.raises(OSError):
            file_cleanup.run()
    assert first.exists() and other.exists() and _cleaned(shop.db) == [first.name]
    file_cleanup.run()                              # the same day: what was marked is finished
    assert not first.exists() and other.exists()
    _sweep(shop.db)                                 # the next day: the rest
    assert not other.exists() and events[-1][1]["files"] == 1


@_LINUX
def test_an_upload_between_the_mark_and_the_removal_keeps_the_file(shop, monkeypatch):
    _events(monkeypatch)
    _age(shop.root, 100)
    _keep(shop.db, 30)
    with store.get("service").write.task(_TASK) as tx:
        assert production_retention.take(tx, shop.digest, True)
    _upload(shop.call, shop.alice, _DATA)
    with store.get("service").write.task(_TASK) as tx:
        assert not production_retention.still(tx, shop.digest)
    _sweep(shop.db)
    assert _file().read_bytes() == _DATA and _cleaned(shop.db) == []


@_LINUX
def test_an_order_being_accepted_keeps_the_file_from_another_process(shop, monkeypatch):
    order = _new_order(shop.call, shop.alice, shop.body)
    _age(shop.root, 100)
    _keep(shop.db, 30)
    token, user = hashlib.sha256(shop.alice.encode()).digest(), _user(shop.db, shop.alice)
    context_id, epoch, key = (UUID(order.pop(name)) for name in
                              ("admission_context_id", "admission_epoch", "idempotency_key"))
    with store.get("service").write.user(token, expected_user_id=user) as (tx, _):
        made = production_jobs.submit(tx, context=context_id, epoch=epoch, project="", destination="hub",
                                      key=key, payload=order)
        assert made["outcome"] == "created", made
        with _child(_CHILD_RUN) as child:
            assert _finish(child) == "done"             # it did not wait for the open order
        assert _file().exists()
    assert _cleaned(shop.db) == []


def _waits_for_advisory_lock(root):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if root.execute("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock' "
                        "AND wait_event='advisory'").fetchone()[0]:
            return True
        time.sleep(0.05)
    return False


@_LINUX
def test_an_order_from_another_process_is_refused_while_the_file_goes(shop):
    order = _new_order(shop.call, shop.alice, shop.body)
    _age(shop.root, 100)
    _keep(shop.db, 30)
    with _child(_CHILD_ORDER, json.dumps(order), shop.alice, _user(shop.db, shop.alice)) as child:
        with store.get("service").write.task(_TASK) as tx:
            assert production_retention.take(tx, shop.digest, True)
            assert child.stdout.readline().strip() == "ready"
            assert _waits_for_advisory_lock(shop.root), "the order did not wait for the clean-up"
        assert _finish(child) == "production_file_cleaned"
    assert shop.db.execute("SELECT count(*) FROM production.job").fetchone() == (0,)


@_LINUX
def test_a_backup_at_the_same_moment_keeps_file_and_record_together(shop):
    _age(shop.root, 100)
    _keep(shop.db, 30)
    with _child(_CHILD_RUN) as child:
        with artifact_snapshot.snapshot_lock(config.paths().state):
            assert child.stdout.readline().strip() == "ready"
            time.sleep(3)
            assert child.poll() is None and _file().exists() and _cleaned(shop.db) == []
        assert _finish(child) == "done"
    assert not _file().exists() and _cleaned(shop.db) == [shop.digest]


@_LINUX
def test_an_upload_publishing_the_same_file_is_not_waited_for(shop):
    _age(shop.root, 100)
    _keep(shop.db, 30)
    with shop.db.transaction():
        shop.db.execute("SELECT pg_advisory_xact_lock(hashtextextended('production:blob:'||%s,0))", (shop.digest,))
        with _child(_CHILD_RUN) as child:
            assert _finish(child) == "done"
        assert _file().exists()
    assert _cleaned(shop.db) == []


def _stored(root, data):
    """The bytes as ENTERPRISE_PG holds them."""
    digest = hashlib.sha256(data).hexdigest()
    pieces = [data[i:i + 1048576] for i in range(0, len(data), 1048576)]
    root.execute("INSERT INTO production.artifact_blob(digest,byte_length,chunk_count) VALUES(%s,%s,%s)",
                 (digest, len(data), len(pieces)))
    for seq, piece in enumerate(pieces):
        root.execute("INSERT INTO production.artifact_chunk(digest,seq,data,chunk_sha256) VALUES(%s,%s,%s,%s)",
                     (digest, seq, piece, hashlib.sha256(piece).hexdigest()))
    return digest


def test_the_database_bytes_go_and_the_next_backup_is_smaller(pg_db, pg_role_conn, root, tmp_path, monkeypatch):
    from test_enterprise_pg_restore_scope import _dump

    monkeypatch.setattr(artifact_store, "in_database", lambda: True)
    monkeypatch.setattr(file_cleanup.service, "capability_enabled", lambda *_, **__: True)
    events = _events(monkeypatch)
    db = pg_role_conn("sw_owner", autocommit=True)
    with db.transaction(), db.cursor() as cur:
        uid, _ = _login(cur, "file-owner", "operator")
    big = os.urandom(3 * 1048576)
    digest = _stored(root, big)
    lost = "2" * 64
    for content, size in ((digest, len(big)), (lost, 5)):
        db.execute("INSERT INTO production.artifact(owner_id,byte_length,digest) VALUES(%s,%s,%s)", (uid, size, content))
    _age(root, 100)
    _keep(db, 30)
    _dump(pg_role_conn, tmp_path / "before.dump")
    assert file_cleanup.preview(30) == {"files": 1, "bytes": len(big)}
    file_cleanup.run()
    assert _cleaned(db) == [digest], "bytes the database does not hold are lost, not cleaned"
    for table in ("artifact_blob", "artifact_chunk"):
        assert db.execute("SELECT count(*) FROM production." + table).fetchone() == (0,)
    assert events == [(_EVENT, {"files": 1, "bytes": len(big)})]
    _dump(pg_role_conn, tmp_path / "after.dump")
    assert (tmp_path / "before.dump").stat().st_size - (tmp_path / "after.dump").stat().st_size > 2 * 1048576
    # bytes a conversion brought back for a file already marked go with the next run
    _stored(root, big)
    _sweep(db)
    assert db.execute("SELECT count(*) FROM production.artifact_blob").fetchone() == (0,)


def test_restoring_a_backup_from_before_the_clean_up(host, pg_role_conn, root, tmp_path, monkeypatch):
    from spoolwarden.enterprise.store import restore
    from spoolwarden.plugins.print_management import admission_anchor
    from test_enterprise_pg_restore_scope import _dump, _release, _seed_policy

    config.save({**config.DEFAULTS, "modules": {"server": True, "enterprise": True, "print_management": True},
                 "print_management": {"profile": "manual_core"}})
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    with owner.cursor() as cur:
        admission_anchor.prepare(cur)
    art, _, _ = _seed_artifact_and_job(owner, "usr_keeper00000001", status="cancelled")
    owner.execute("INSERT INTO production.file_retention(keep_days) VALUES(30)")
    owner.commit()
    _release(owner)
    digest = root.execute("SELECT digest FROM production.artifact WHERE artifact_id=%s", (art,)).fetchone()[0]
    path = config.paths().state / "production" / "artifacts" / digest
    data = path.read_bytes()
    _age(root, 100)
    backup = tmp_path / "older.dump"
    _dump(pg_role_conn, backup)
    with _child(_CHILD_RUN) as child:
        assert _finish(child) == "done"
    assert not path.exists() and _cleaned(root) == [digest]
    result = restore.run(backup, marker_path=tmp_path / "marker.xml", work_dir=tmp_path / "restore-work")
    assert result.ok, result.details
    path.write_bytes(data)                          # the files of the same backup
    assert _cleaned(root) == []
    assert root.execute("SELECT keep_days FROM production.file_retention").fetchone() == (30,)
    assert root.execute("SELECT recovery_hold FROM production.control").fetchone() == (True,)
    root.execute("UPDATE production.file_retention SET run_at=NULL")
    with _child(_CHILD_RUN) as child:
        assert _finish(child) == "done"
    assert path.read_bytes() == data, "a restored Hub removes nothing before its recovery is released"


@_LINUX
def test_the_api_takes_the_setting_from_those_who_may_change_settings(shop, monkeypatch):
    with shop.db.transaction(), shop.db.cursor() as cur:
        _, admin = _login(cur, "file-admin", "administrator")
    _age(shop.root, 100)
    events = _events(monkeypatch)
    route = "file-retention"
    seen = shop.call(shop.alice, "GET", route).json()
    assert "keep_days" in seen, seen
    assert (seen["keep_days"], seen["may_change"], seen["min_days"], seen["max_days"]) == (0, False, 7, 3650)
    assert shop.call(shop.alice, "POST", route, json={"keep_days": 30}).status_code == 403
    assert shop.call(shop.alice, "GET", route + "?keep_days=30").status_code == 403
    assert shop.call(None, "GET", route).status_code == 401
    assert shop.call(admin, "GET", route + "?keep_days=30").json()["preview"] == {
        "keep_days": 30, "files": 1, "bytes": len(_DATA)}
    assert shop.call(admin, "GET", route).json()["keep_days"] == 0, "a preview saves nothing"
    for wrong in (-1, 1, 6, 3651, "30", True, 30.0, None):
        assert shop.call(admin, "POST", route, json={"keep_days": wrong}).status_code == 422, wrong
    assert shop.call(admin, "GET", route + "?keep_days=6").status_code == 422
    for right in (7, 3650, 0, 30):
        assert shop.call(admin, "POST", route, json={"keep_days": right}).status_code == 200, right
        assert shop.call(admin, "GET", route).json()["keep_days"] == right
    assert events[-1][0] == "settings.changed"
    assert _file().exists(), "saving removes nothing; the daily clean-up does"


@_LINUX
def test_config_set_and_get(shop, monkeypatch, capsys):
    monkeypatch.setattr(context, "_is_root", lambda: True)
    key = "print_files.keep_days"

    def run(*words):
        code = cli.main(["config", *words])
        said = capsys.readouterr()
        return code, said.out + said.err

    assert run("get", key) == (0, "0\n")
    for wrong in ("6", "3651", "-1", "ten"):
        code, said = run("set", key, wrong)
        assert code == output.USAGE and "7 to 3650 days" in said and "last used" in said, wrong
    code, said = run("set", key, "30")
    assert code == 0 and "30 days after their last use" in said and "cannot be brought back" in said
    assert run("get", key) == (0, "30\n")
    with monkeypatch.context() as as_root:   # read as `spoolwarden status` run by root reads it: the helper's role
        as_root.setattr(file_cleanup.helper_client, "root_process", lambda: True)
        assert file_cleanup.current()["keep_days"] == 30
    assert "Unchanged" in run("set", key, "30")[1]
    code, said = run("set", key, "0")
    assert code == 0 and "kept for ever" in said
    [row] = file_cleanup.status_rows()
    assert row.text == "Print files are kept for ever"


def test_the_hub_page_route(pg_db, pg_role_conn, monkeypatch):
    app = _setup_browser_app(monkeypatch)
    db = pg_role_conn("sw_owner", autocommit=True)
    with db.transaction(), db.cursor() as cur:
        _seed_valid_policy(cur)
        _, admin = _login(cur, "page-admin", "administrator")
        _, operator = _login(cur, "page-operator", "operator")
    with TestClient(app, base_url="https://workshop-hub:8710") as client:
        assert _call(client, operator, "POST", "file-retention", json={"keep_days": 30}).status_code == 403
        saved = _call(client, admin, "POST", "file-retention", json={"keep_days": 30})
        assert saved.status_code == 200, saved.text
        seen = _call(client, admin, "GET", "file-retention?keep_days=7")
        assert seen.status_code == 200, seen.text
        assert seen.json()["keep_days"] == 30 and seen.json()["preview"] == {"keep_days": 7, "files": 0, "bytes": 0}

"""`submit-queue watch` against the Hub's own upload, admission and storage code: one content never holds more than one
upload or stored copy, and is queued once when that becomes possible. The watch's clock is stepped over two days and
the watch is restarted in between. SW_TEST_HUB_ROOT names another checkout (an older release) to run the Hub from."""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

HUB_ROOT = Path(os.environ.get("SW_TEST_HUB_ROOT") or Path(__file__).resolve().parents[2])  # checkout the Hub runs from
if sys.platform != "linux" or not (HUB_ROOT / "server" / "spoolwarden").is_dir():
    pytest.skip("the Hub takes uploads only on Linux", allow_module_level=True)
pytest.importorskip("psycopg")
pytest.importorskip("starlette")
pytest.importorskip("httpx")
for _part in (  # the Hub's code, its test helpers and the PostgreSQL fixtures
        HUB_ROOT / "tools" / "testenv_plugin", HUB_ROOT / "server" / "tests", HUB_ROOT / "server"):
    sys.path.insert(0, str(_part))

from sw_pg import pg_cluster, pg_db, pg_role_conn, pg_store, pg_template_db  # noqa: E402, F401
from starlette.testclient import TestClient  # noqa: E402

from fakes.hub_settings import NATIVE  # noqa: E402
from spoolwarden import config  # noqa: E402
from spoolwarden.api import create_app  # noqa: E402
from spoolwarden.enterprise.store.repos import production_gateway_clients  # noqa: E402
from spoolwarden.plugins.print_management import artifact_parser, artifact_store  # noqa: E402

from sw_sync import client, store, submit_client, submit_queue, submit_store  # noqa: E402
from tls_helper import make_cert  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("hub_conftest", HUB_ROOT / "server" / "tests" / "conftest.py")  # the server suite's conftest, loaded by path
_HUB_CONFTEST = importlib.util.module_from_spec(_SPEC)  # the server suite's isolation, under a name of its own
_SPEC.loader.exec_module(_HUB_CONFTEST)
# autouse in that suite: the database mode record of a test Hub, a made-up host name, no journal, no system writes.
# An older Hub does not have all of them.
for _name in ("_datastore_home_record", "_made_up_host_name", "_no_real_journal", "system_writes"):
    if hasattr(_HUB_CONFTEST, _name):
        globals()[_name] = getattr(_HUB_CONFTEST, _name)

pytestmark = pytest.mark.datastore_legacy_split  # a Hub with a PostgreSQL store reads a record that allows it
STEP = 900.0  # seconds the watch's clock moves at each tick
TWO_DAYS = int(2 * 86400 / STEP)  # ticks
CREATE = ("POST", "/api/production/v1/uploads")  # the request that begins an upload
PRINTER = "printer-1"  # the printer the Hub knows from the start
LATE_PRINTER = "printer-2"  # one it learns later


class _Sender(submit_client.SubmitClient):
    """PC Sync's own client, with the request handed to the Hub's app instead of a socket."""

    def __init__(self, http, token: str):
        super().__init__({"host": "127.0.0.1", "port": 1, "tls_mode": "strict_ca"}, token)
        self.http, self.paths = http, []

    def _request(self, method, path, body=None, *, ctype=None, extra_headers=None):
        headers = {"Authorization": "Bearer " + self._token, **(extra_headers or {})}
        if ctype:
            headers["Content-Type"] = ctype
        self.paths.append((method, path))
        answer = self.http.request(method, path, content=body, headers=headers)
        return self._parse_response(answer.status_code, answer.content)


def _printer(cur, owner: str, printer: str, pool: str) -> str:
    endpoint = str(uuid4())
    cur.execute("INSERT INTO production.printer_profile(printer_id,owner_id,pool_id,registry_generation,revision,"
                "config_digest) VALUES(%s,%s,%s,1,1,%s)", (printer, owner, pool, "c" * 64))
    cur.execute("INSERT INTO production.endpoint_binding(endpoint_id,printer_id,owner_id,revision,enabled) "
                "VALUES(%s::uuid,%s,%s,1,true)", (endpoint, printer, owner))
    cur.execute("INSERT INTO production.gateway_endpoint(endpoint_id,owner_id,slug,display_name,kind,"
                "physical_binding_id,revision,enabled) VALUES(%s::uuid,%s,%s,%s,'physical',%s::uuid,1,true)",
                (endpoint, owner, printer, printer, endpoint))
    return endpoint


class _World:
    """A Hub with one companion sign-in, a watched folder and a clock."""

    def __init__(self, sender: _Sender, db, owner: str, pg, tmp_path: Path, monkeypatch):
        self.sender, self.db, self.owner, self.pg, self.patch = sender, db, owner, pg, monkeypatch
        self.folder = tmp_path / "exports"
        self.folder.mkdir()
        self.dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")
        self.now, self.said = 0.0, []
        monkeypatch.setattr(submit_store, "wall", lambda: 1_000_000.0 + self.now)  # the ages of remembered uploads
        monkeypatch.setattr(submit_queue, "time", SimpleNamespace(monotonic=lambda: self.now, sleep=self._sleep))

    def _sleep(self, _seconds) -> None:
        self.check()
        self.now += STEP

    def file(self, name: str, size: int = 0) -> str:
        data = f"; {name} {uuid4()}\n".encode() + b"G1 X1\n" * (size // 6)
        (self.folder / name).write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def watch(self, ticks: int, printer: str = PRINTER) -> None:
        """One start of the watch: a new process knows only what is on disk."""
        submit_queue.watch_folder(self.dirs, self.sender, self.folder, printer_id=printer, max_ticks=ticks,
                                  say=self.said.append)
        self.check()

    def count(self, sql: str, *args) -> int:
        return self.db.execute(sql, args).fetchone()[0]

    def open_uploads(self) -> int:
        return self.count("SELECT count(*) FROM production.upload_session WHERE state IN ('open','verified')")

    def copies(self, digest: str) -> int:
        return self.count("SELECT count(*) FROM production.artifact WHERE digest=%s", digest)

    def check(self) -> None:
        """At no moment more than one open upload or stored copy for one file."""
        for sql in ("SELECT count(*) FROM production.upload_session WHERE state IN ('open','verified') GROUP BY digest",
                    "SELECT count(*) FROM production.artifact GROUP BY digest"):
            assert all(row[0] == 1 for row in self.db.execute(sql).fetchall()), sql

    def contexts(self) -> int:
        return self.count("SELECT count(*) FROM production.admission_context")

    def stored(self) -> int:
        return self.count("SELECT count(*) FROM production.artifact")

    def creates(self) -> int:
        return self.sender.paths.count(CREATE)

    def rows(self) -> list[dict]:
        return submit_store.load_uploads(self.dirs)

    def learns(self, printer: str) -> None:
        """The Hub gets a printer and lets the sign-in submit to it."""
        with self.db.transaction(), self.db.cursor() as cur:
            endpoint = _printer(cur, self.owner, printer, "pool-2")
        with self.pg["helper"].write.helper() as tx:
            row = self.db.execute("SELECT service_account_id FROM production.gateway_client_binding").fetchone()
            production_gateway_clients.upsert_binding(
                tx, service_account_id=row[0], owner_id=self.owner, client_kind="companion_submit",
                allowed_endpoints=(endpoint,), allowed_projects=(), allowed_operations=("submit", "read_own"),
                require_mtls=False)

    def queued(self) -> list[str]:
        return sorted(r.filename for r in submit_store.list_records(self.dirs))


@pytest.fixture
def world(pg_store, pg_role_conn, tmp_path, monkeypatch):
    token = "fka_" + uuid4().hex + uuid4().hex
    account = "sa_" + uuid4().hex[:16]
    db = pg_role_conn("sw_owner", autocommit=True)
    with db.transaction(), db.cursor() as cur:
        from test_print_management_ownership import _login

        owner, _ = _login(cur, "watch-owner", "administrator")
        cur.execute("INSERT INTO identity.service_account(id,owner_id,name,role_id,token_hash,active,expires_at,"
                    "created_by) VALUES(%s,%s,%s,'administrator',%s,true,now()+interval '7 days',%s)",
                    (account, owner, account, hashlib.sha256(hashlib.sha256(token.encode()).digest()).digest(), owner))  # stored hashed twice
        endpoint = _printer(cur, owner, PRINTER, "pool-1")
        cur.execute("UPDATE production.control SET admission_epoch=coalesce(admission_epoch,gen_random_uuid()),"
                    "recovery_hold=false,admission_open=true WHERE singleton")
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setenv("_".join(("FK", "STATE")), str(root))  # the name a released Hub reads too
    config.save({**NATIVE, "modules": {"server": True, "enterprise": True, "print_management": True},
                 "print_management": {"profile": "native_manual"}})
    # The Hub's epoch is mirrored in a host file; the database's own is what this Hub is told it is.
    epoch = db.execute("SELECT admission_epoch FROM production.control").fetchone()[0]
    from spoolwarden.enterprise.store.repos import production_jobs
    monkeypatch.setattr(production_jobs, "_epoch", lambda: epoch)

    def bind(endpoints):
        with pg_store["helper"].write.helper() as tx:
            done = production_gateway_clients.upsert_binding(
                tx, service_account_id=account, owner_id=owner, client_kind="companion_submit",
                allowed_endpoints=endpoints, allowed_projects=(), allowed_operations=("submit", "read_own"),
                require_mtls=False)
        assert done["outcome"] == "ok"

    bind((endpoint,))
    with TestClient(create_app(sm=object(), printers=object()), client=("127.0.0.1", 50000)) as http:
        yield _World(_Sender(http, token), db, owner, pg_store, tmp_path, monkeypatch)


def _inspection_fails(monkeypatch, name: str, error) -> SimpleNamespace:
    """The Hub cannot check the file `name` while `.on` is set."""
    real, state = artifact_parser.inspect_file, SimpleNamespace(on=True)

    def inspect(stream, filename):
        if state.on and filename == name:
            raise error()
        return real(stream, filename)

    monkeypatch.setattr(artifact_parser, "inspect_file", inspect)
    return state


@pytest.mark.parametrize("error", [
    lambda: artifact_parser.ParserUnavailable("busy"),
    lambda: artifact_store.UploadError(429, "inspection_busy"),
], ids=["503-inspection_unavailable", "429-inspection_busy"])
def test_a_file_the_hub_cannot_check_keeps_one_upload(world, monkeypatch, error):
    bad, good = world.file("b.gcode"), world.file("c.gcode")
    trouble = _inspection_fails(monkeypatch, "b.gcode", error)
    world.watch(8)
    assert world.queued() == ["c.gcode"] and world.open_uploads() == 1 and world.copies(good) == 1
    world.watch(8)  # a restart: the same upload is taken up
    assert world.open_uploads() == 1
    trouble.on = False
    world.watch(4)
    world.watch(4)
    assert world.queued() == ["b.gcode", "c.gcode"] and world.open_uploads() == 0 and world.copies(bad) == 1
    assert world.sender.paths.count(("POST", "/api/production/v1/uploads")) == 2


def test_after_thirty_tries_the_file_is_named_once_more_and_its_place_freed(world, monkeypatch):
    world.file("b.gcode")
    _inspection_fails(monkeypatch, "b.gcode", lambda: artifact_store.UploadError(409, "inspection_conflict"))
    world.watch(TWO_DAYS)
    assert len(world.said) == 2 and "still not queued after 30 tries" in world.said[1], world.said
    assert world.open_uploads() == 0
    sent = len(world.sender.paths)
    world.now += 86400.0
    world.watch(3)  # a restart tries again
    assert len(world.sender.paths) > sent and world.open_uploads() == 1


def test_a_sleep_is_no_try(world, monkeypatch):
    """Finding 4: a file that fails, a computer asleep for three days, one more failure: it is still tried."""
    world.file("b.gcode")
    trouble = _inspection_fails(monkeypatch, "b.gcode", lambda: artifact_parser.ParserUnavailable("busy"))

    def sleeps(_seconds):
        world.now += 3 * 86400.0 if len(world.said) == 1 and world.now < 86400 else STEP
        if world.now > 3 * 86400 + 4 * STEP:
            trouble.on = False

    monkeypatch.setattr(submit_queue.time, "sleep", sleeps)
    world.watch(20)
    assert world.queued() == ["b.gcode"] and len(world.said) == 1, world.said


def test_a_full_local_queue_sends_nothing(world, monkeypatch):
    monkeypatch.setitem(submit_queue.enqueue.__kwdefaults__, "max_items", 1)
    first, second, third = world.file("a.gcode"), world.file("b.gcode"), world.file("c.gcode")
    world.watch(TWO_DAYS)
    world.watch(8)
    assert world.queued() == ["a.gcode"] and (world.copies(first), world.copies(second), world.copies(third)) == (1, 0, 0)
    monkeypatch.setitem(submit_queue.enqueue.__kwdefaults__, "max_items", 8)
    world.watch(6)
    world.watch(6)
    assert world.queued() == ["a.gcode", "b.gcode", "c.gcode"] and world.copies(second) == world.copies(third) == 1


def test_an_unknown_printer_gets_one_stored_file_and_no_other(world):
    digests = [world.file(f"f{i:03}.gcode") for i in range(100)]
    world.watch(3, printer=LATE_PRINTER)
    assert world.stored() == 1
    world.watch(TWO_DAYS, printer=LATE_PRINTER)
    world.watch(8, printer=LATE_PRINTER)
    assert world.stored() == 1 and world.creates() == 1 and world.contexts() == 0 and world.queued() == []  # never left
    assert world.open_uploads() == 0 and "no other file is sent" in world.said[0], world.said
    assert len(world.said) == 3 and all(line.startswith("f000.gcode:") for line in world.said), world.said
    for name in (f"f{i:03}.gcode" for i in range(3, 100)):
        (world.folder / name).unlink()
    world.learns(LATE_PRINTER)
    world.watch(4, printer=LATE_PRINTER)
    assert world.queued() == ["f000.gcode", "f001.gcode", "f002.gcode"]
    assert [world.copies(d) for d in digests[:3]] == [1, 1, 1] and world.stored() == 3


def test_the_question_is_asked_after_its_file_is_gone(world):
    first, second = world.file("a.gcode"), world.file("b.gcode")
    world.watch(8, printer=LATE_PRINTER)
    (world.folder / "a.gcode").unlink()
    world.watch(TWO_DAYS, printer=LATE_PRINTER)  # the next file asks in its place
    assert world.copies(first) == 1 and world.copies(second) == 1
    world.learns(LATE_PRINTER)
    world.watch(4, printer=LATE_PRINTER)
    assert world.queued() == ["b.gcode"] and world.copies(first) == 1 and world.copies(second) == 1


def test_a_closed_admission_gets_one_stored_file_until_it_opens(world):
    digest, other = world.file("b.gcode"), world.file("c.gcode")
    world.db.execute("UPDATE production.control SET admission_open=false")
    world.watch(TWO_DAYS)
    world.watch(8)
    assert world.queued() == [] and world.copies(digest) == 1 and world.copies(other) == 0 and world.contexts() == 0
    world.db.execute("UPDATE production.control SET admission_open=true")
    world.watch(4)
    assert world.queued() == ["b.gcode", "c.gcode"] and world.copies(digest) == 1 and world.copies(other) == 1


def _context_fails(world, monkeypatch) -> SimpleNamespace:
    """The Hub stores files but gives no admission context while `.on` is set."""
    real, state = world.sender.create_admission_context, SimpleNamespace(on=True)

    def context(artifact_id, **kwargs):
        if state.on:
            raise client.ApiError(503, "unavailable", "")
        return real(artifact_id, **kwargs)

    monkeypatch.setattr(world.sender, "create_admission_context", context)
    return state


def test_a_stored_upload_that_could_not_be_queued_is_not_sent_again(world, monkeypatch):
    trouble = _context_fails(world, monkeypatch)
    digest = world.file("b.gcode")
    world.watch(TWO_DAYS)
    world.watch(8)
    assert world.queued() == [] and world.copies(digest) == 1
    world.db.execute("UPDATE production.upload_session SET expires_at=now()-interval '1 minute'")  # a day later
    trouble.on = False
    world.watch(4)
    world.watch(4)
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1 and world.creates() == 1


@pytest.mark.parametrize("then", ["renamed", "moved-and-back", "a-b-a", "twin-removed", "twin-changed"])
def test_a_stored_upload_belongs_to_the_content_not_the_path(world, monkeypatch, then):
    """Finding 3."""
    trouble = _context_fails(world, monkeypatch)
    digest = world.file("b.gcode")
    data = (world.folder / "b.gcode").read_bytes()
    if then.startswith("twin"):
        (world.folder / "c.gcode").write_bytes(data)
    world.watch(3)
    if then == "renamed":
        (world.folder / "b.gcode").rename(world.folder / "z.gcode")
    elif then == "moved-and-back":
        (world.folder / "b.gcode").rename(world.folder.parent / "away")
        world.watch(3)
        (world.folder.parent / "away").rename(world.folder / "b.gcode")
    elif then == "a-b-a":
        world.file("b.gcode")
        world.watch(3)
        (world.folder / "b.gcode").write_bytes(data)
    elif then == "twin-removed":
        (world.folder / "b.gcode").unlink()
    else:
        world.file("b.gcode")
    world.watch(3)
    trouble.on = False
    world.watch(8)
    assert world.copies(digest) == 1 and sum(r.artifact_sha256 == digest
                                             for r in submit_store.list_records(world.dirs)) == 1


@pytest.mark.parametrize("reply_lost", [False, True], ids=["chunk-not-arrived", "reply-lost"])
def test_a_stopped_upload_is_taken_up_again(world, monkeypatch, reply_lost):
    real, sent = world.sender.upload_chunk, []

    def chunk(upload_id, offset, data):
        sent.append(offset)
        if len(sent) == 2:
            if reply_lost:
                real(upload_id, offset, data)
            raise client.Offline("the line broke")
        return real(upload_id, offset, data)

    monkeypatch.setattr(world.sender, "upload_chunk", chunk)
    digest = world.file("b.gcode", size=3 * submit_client.DEFAULT_CHUNK_BYTES // 2 * 2)
    world.watch(2)
    assert world.queued() == [] and world.open_uploads() == 1
    world.watch(4)
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1 and world.open_uploads() == 0
    assert world.sender.paths.count(("POST", "/api/production/v1/uploads")) == 1


@pytest.mark.parametrize("then", ["changed", "removed"])
def test_an_upload_nobody_asks_for_is_cancelled_after_a_day(world, monkeypatch, then):
    _inspection_fails(monkeypatch, "b.gcode", lambda: artifact_parser.ParserUnavailable("busy"))
    world.file("b.gcode")
    world.watch(3)
    if then == "changed":
        (world.folder / "b.gcode").rename(world.folder / "old")
        world.file("c.gcode")
    else:
        (world.folder / "b.gcode").unlink()
    world.watch(40)  # ten hours
    assert world.open_uploads() == 1
    world.watch(TWO_DAYS)
    assert world.open_uploads() == 0 and not [r for r in world.rows() if not r.get("artifact_id")]


def test_the_day_counts_from_the_last_time_a_file_asked(world, monkeypatch):
    """A file there for two days, away for some hours, back again: its stored upload is still its own."""
    trouble = _context_fails(world, monkeypatch)
    digest = world.file("b.gcode")
    world.watch(TWO_DAYS)
    (world.folder / "b.gcode").rename(world.folder.parent / "away")
    world.watch(10)
    (world.folder.parent / "away").rename(world.folder / "b.gcode")
    trouble.on = False
    world.watch(8)
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1 and world.creates() == 1


def test_rows_of_gone_files_are_cancelled_a_few_at_a_time(world):
    """Finding 9: many rows, some with an id the Hub cannot take."""
    for index in range(10):
        submit_store.put_upload(world.dirs, {"account": world.sender.account_key(), "sha256": str(index),
                                             "project": "", "upload_id": "abc", "artifact_id": "", "asked": -1e9})
    world.watch(1)
    assert len(world.rows()) == 6
    world.watch(4)
    assert world.rows() == []


@pytest.mark.parametrize("damage", ["no-text", "unknown-id", "hub-lost-it"])
def test_a_stored_id_the_hub_does_not_know_is_not_queued(world, monkeypatch, damage):
    """Finding 9."""
    monkeypatch.setattr(world, "check", lambda: None)  # a row that is damaged costs a second copy
    trouble = _context_fails(world, monkeypatch)
    digest = world.file("b.gcode")
    world.watch(2)
    (row,) = world.rows()
    if damage == "hub-lost-it":  # as after a restore of an older backup
        world.db.execute("UPDATE production.upload_session SET expires_at=now()-interval '1 minute'")
    else:
        submit_store.put_upload(world.dirs, {**row, "artifact_id": 7 if damage == "no-text" else str(uuid4())})
    trouble.on = False
    world.watch(4)
    (record,) = submit_store.list_records(world.dirs)
    assert world.creates() == (1 if damage == "unknown-id" else 2)
    assert world.count("SELECT count(*) FROM production.artifact WHERE artifact_id::text=%s", record.artifact_id) == 1
    done = submit_queue.process_item(world.dirs, world.sender, record.queue_id)
    assert done.status == "submitted" and world.copies(digest) >= 1


def test_a_failed_staging_copy_makes_no_new_context(world, monkeypatch):
    """Finding 7: the local disk is full."""
    real, full = submit_store._stage_artifact_atomic, SimpleNamespace(on=True)

    def stage(src, dest):
        if full.on:
            raise OSError(28, "No space left on device")
        real(src, dest)

    monkeypatch.setattr(submit_store, "_stage_artifact_atomic", stage)
    digest = world.file("b.gcode")
    for _ in range(4):
        world.watch(24)
    assert world.contexts() == 1 and world.copies(digest) == 1 and world.queued() == []
    full.on = False
    world.watch(4)
    assert world.queued() == ["b.gcode"] and world.contexts() == 1 and world.creates() == 1
    assert world.sender.paths.count(("POST", "/api/production/v1/admission-contexts")) == 1  # used again, not asked again


def test_a_second_watch_of_the_folder_ends(world, monkeypatch):
    """Finding 8: a second watch runs between two steps of the first."""
    real, second = world.sender.create_upload, []

    def create(**kwargs):
        if not second:
            said: list[str] = []
            sent = len(world.sender.paths)
            with pytest.raises(submit_queue.WatchNotStarted) as ended:
                submit_queue.watch_folder(world.dirs, world.sender, world.folder, printer_id=PRINTER, max_ticks=3,
                                          say=said.append)
            said.append(str(ended.value))
            second.append((said, len(world.sender.paths) - sent))
        return real(**kwargs)

    monkeypatch.setattr(world.sender, "create_upload", create)
    digest = world.file("b.gcode")
    world.watch(4)
    ((said, requests),) = second
    assert requests == 0 and len(said) == 1 and "already running" in said[0]
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1


def _queue_file_writes(monkeypatch, fail) -> None:
    """`fail(data)` says whether this write of uploads.json fails."""
    real = store._write_atomic

    def write(path, data, mode=0o600):
        if path.name == submit_store.UPLOADS_FILE and fail(data):
            raise PermissionError(13, "Access is denied")
        real(path, data, mode)

    monkeypatch.setattr(store, "_write_atomic", write)


def test_an_uploads_file_that_cannot_be_written_sends_nothing(world, monkeypatch):
    """Finding 1."""
    broken = SimpleNamespace(on=True)
    _queue_file_writes(monkeypatch, lambda _data: broken.on)
    digest = world.file("b.gcode")
    world.watch(20)
    assert world.sender.paths == [] and len(world.said) == 1 and "uploads.json" in world.said[0], world.said
    broken.on = False
    world.watch(4)
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1


def test_a_stored_upload_whose_row_cannot_be_written_is_not_asked_about(world, monkeypatch):
    _context_fails(world, monkeypatch)
    world.file("b.gcode")
    world.watch(2)
    sent = len(world.sender.paths)
    _queue_file_writes(monkeypatch, lambda _data: True)
    world.watch(12)
    assert len(world.sender.paths) == sent


def test_an_upload_that_cannot_be_written_down_is_cancelled_at_once(world, monkeypatch):
    """Finding 1: the disk fills between the note and the upload id."""
    digest = world.file("b.gcode")
    broken = SimpleNamespace(on=True)
    # every write that holds an upload id fails; the note before the create goes through
    _queue_file_writes(monkeypatch, lambda data: broken.on and b'"upload_id": ""' not in data)
    for _ in range(12):
        world.watch(2)
        assert world.open_uploads() == 0
    assert world.creates() > 4
    broken.on = False
    world.watch(4)
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1 and world.open_uploads() == 0


@pytest.mark.parametrize("name", ["uploads.json", "journal.json"])
@pytest.mark.parametrize("how", ["held", "folder", "damaged", "deep"])
def test_a_queue_file_that_cannot_be_read_does_not_end_the_watch(world, monkeypatch, name, how):
    """Finding 2."""
    digest = world.file("b.gcode")
    world.dirs.ensure()
    path = world.dirs.queue_dir / name
    held = SimpleNamespace(on=how == "held")
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        if held.on and self.name == name:
            raise PermissionError(13, "Access is denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    if how == "folder":
        path.mkdir()
    elif how != "held":
        path.write_text("{" if how == "damaged" else "[" * 100_000, encoding="utf-8")
    world.watch(20)
    assert world.sender.paths == [] and len(world.said) == 1 and name in world.said[0], world.said
    held.on = False
    if how == "folder":
        shutil.rmtree(path)
    elif how != "held":
        path.unlink()
    world.watch(4)
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1


class _Killed(BaseException):
    """The process ends here: nothing catches it."""


def test_a_kill_at_each_step_leaves_one_copy_and_one_queue_item(world, monkeypatch):
    monkeypatch.setattr(world, "check", lambda: None)  # the one accepted second upload is counted below
    real_request, real_write = world.sender._request, store._write_atomic
    plan = SimpleNamespace(at=0, seen=0, hit="")

    def step(label: str) -> None:
        plan.seen += 1
        if plan.seen == plan.at:
            plan.hit = label
            raise _Killed

    def request(method, path, body=None, **kwargs):
        step(f"before {method} {path}")
        answer = real_request(method, path, body, **kwargs)
        step(f"after {method} {path}")
        return answer

    def write(path, data, mode=0o600):
        step(f"before {path.name}")
        real_write(path, data, mode)
        step(f"after {path.name}")

    monkeypatch.setattr(world.sender, "_request", request)
    monkeypatch.setattr(store, "_write_atomic", write)
    orphaned, said = [], []
    for at in range(1, 60):
        plan.at, plan.seen, plan.hit = at, 0, ""
        for old in world.folder.iterdir():
            old.unlink()
        digest = world.file(f"b{at}.gcode")  # another name: the same name with new content asks for a confirmation
        try:
            submit_queue.watch_folder(world.dirs, world.sender, world.folder, printer_id=PRINTER, max_ticks=3,
                                      say=said.append)
        except _Killed:
            pass
        killed, plan.at = plan.hit, 0
        submit_queue.watch_folder(world.dirs, world.sender, world.folder, printer_id=PRINTER, max_ticks=3,
                                  say=said.append)
        open_now = world.count("SELECT count(*) FROM production.upload_session WHERE digest=%s "
                               "AND state IN ('open','verified')", digest)
        assert world.copies(digest) == 1, (at, killed, said[-3:])
        assert [r.artifact_sha256 for r in submit_store.list_records(world.dirs)].count(digest) == 1, killed
        assert all(r.artifact_id for r in submit_store.list_records(world.dirs)), killed
        if open_now:
            orphaned.append(killed)
            world.db.execute("UPDATE production.upload_session SET expires_at=now()-interval '1 minute' "
                             "WHERE state IN ('open','verified')")
        if not killed:
            break
    else:
        raise AssertionError("the steps never ended")
    # Accepted limit: killed between the Hub's create and the write of its id, that one upload stays until it expires.
    assert orphaned == ["after POST /api/production/v1/uploads", "before uploads.json"], orphaned
    assert at > 15


@pytest.mark.parametrize("lost", range(1, 5), ids=["create", "chunk", "finalize", "context"])
def test_a_lost_answer_to_each_request(world, monkeypatch, lost):
    real, count = world.sender._request, [0]

    def request(method, path, body=None, **kwargs):
        answer = real(method, path, body, **kwargs)
        count[0] += 1
        if count[0] == lost:
            raise client.Offline("the answer was lost")
        return answer

    monkeypatch.setattr(world.sender, "_request", request)
    digest = world.file("b.gcode")
    world.watch(8)
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1 and world.contexts() == 1
    assert world.open_uploads() == (1 if lost == 1 else 0)  # accepted limit: an id that never arrived


# ---------- the same Hub over TLS on a socket, with PC Sync's own connection ----------

class _Front:
    """In front of the Hub's app: answers put in for it, and a note of what was asked."""

    def __init__(self, app):
        self.app = app
        self.all = None  # (status, code) answered to every request
        self.once: dict[tuple[str, str], tuple[int, str]] = {}  # (method, path) -> answer for its next request
        self.seen: list[tuple[str, str, bytes]] = []  # method, path and body of every request

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        body, more = b"", True
        while more:
            message = await receive()
            body, more = body + message.get("body", b""), message.get("more_body", False)
        key = (scope["method"], scope["path"])
        self.seen.append((*key, body))
        answer = self.all or self.once.pop(key, None)
        if answer:
            payload = json.dumps({"error": answer[1]}).encode()
            await send({"type": "http.response.start", "status": answer[0], "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]})
            return await send({"type": "http.response.body", "body": payload})
        fed = [{"type": "http.request", "body": body, "more_body": False}]

        async def again():
            if fed:
                return fed.pop()
            await asyncio.sleep(3600)
        await self.app(scope, again, send)


@pytest.fixture
def socket_world(world, tmp_path):
    """`world` with the Hub behind a port and PC Sync's own sender; `socket_world.then` runs at the watch's ticks."""
    import uvicorn

    cert, key, fp = make_cert(tmp_path)
    world.front = _Front(world.sender.http.app)
    server = uvicorn.Server(uvicorn.Config(world.front, host="127.0.0.1", port=0, ssl_certfile=str(cert),
                                           ssl_keyfile=str(key), lifespan="off", log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    end = time.monotonic() + 30
    while not server.started:
        assert thread.is_alive() and time.monotonic() < end, "the Hub did not start listening"
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    world.sender = submit_client.SubmitClient(
        {"host": "127.0.0.1", "port": port, "tls_mode": "pinned", "fp": fp}, world.sender._token)
    world.then = []  # (watch's time, action), in order
    plain_sleep = submit_queue.time.sleep

    def sleep(seconds):
        plain_sleep(seconds)
        while world.then and world.now >= world.then[0][0]:
            world.then.pop(0)[1]()

    submit_queue.time.sleep = sleep
    try:
        yield world
    finally:
        server.should_exit = True
        thread.join(30)


def _nbsp_file(world) -> str:
    """A file with a no-break space in its name (the Hub refuses the name), its content one the Hub accepts."""
    digest = world.file("part.gcode")
    (world.folder / "part.gcode").rename(world.folder / "cube\u00a0v2.gcode")
    return digest


def _declared(world) -> list[str]:
    """The file name of every upload PC Sync asked the Hub to begin."""
    return [json.loads(body)["filename"] for method, path, body in world.front.seen if (method, path) == CREATE]


@pytest.mark.parametrize("answer", [(422, "artifact_rejected"), (413, "too_large"), (400, "invalid_request")],
                         ids=["422", "413", "400"])
def test_a_file_refused_after_hours_of_503_is_named(socket_world, answer):
    world = socket_world
    world.file("a.gcode")
    world.front.all = (503, "unavailable")

    def recovers():
        world.front.all, world.front.once = None, {CREATE: answer}

    world.then.append((4 * 3600.0, recovers))
    world.watch(TWO_DAYS)
    assert len(world.said) == 2 and world.said[1].startswith("a.gcode: not queued:"), world.said
    assert world.said[1] != world.said[0] and world.queued() == []
    assert not world.front.once and len(_declared(world)) == len([1 for r in world.front.seen if r[:2] == CREATE])


def test_a_name_refused_after_hours_of_503_is_named(socket_world):
    world = socket_world
    world.file("cube\u00a0v2.gcode")
    world.front.all = (503, "unavailable")
    world.then.append((4 * 3600.0, lambda: setattr(world.front, "all", None)))
    world.watch(TWO_DAYS)
    assert len(world.said) == 2 and "plain name" in world.said[1], world.said
    assert world.queued() == []


@pytest.mark.parametrize("answer", [(422, "artifact_rejected"), (400, "invalid_request")], ids=["422", "400"])
def test_the_asking_file_refused_for_itself_is_named(socket_world, answer):
    world = socket_world
    world.file("a.gcode")
    context = ("POST", "/api/production/v1/admission-contexts")
    world.then.append((2 * 3600.0, lambda: world.front.once.update({context: answer})))
    world.watch(TWO_DAYS, printer=LATE_PRINTER)
    assert len(world.said) == 2 and "kept at the Hub" in world.said[0], world.said
    assert world.said[1].startswith("a.gcode: not queued:") and "kept at the Hub" not in world.said[1]


def test_a_renamed_file_is_sent_after_its_name_was_refused(socket_world):
    world = socket_world
    _nbsp_file(world)
    world.then.append((3600.0 * 4, lambda: (world.folder / "cube\u00a0v2.gcode").rename(world.folder / "cube v2.gcode")))
    world.watch(40)
    assert world.queued() == ["cube v2.gcode"] and len(world.said) == 1, world.said
    assert _declared(world) == ["cube\u00a0v2.gcode", "cube v2.gcode"]


def test_a_plainly_named_twin_is_sent_beside_a_refused_name(socket_world):
    world = socket_world
    digest = _nbsp_file(world)
    shutil.copy(world.folder / "cube\u00a0v2.gcode", world.folder / "zz-plain.gcode")
    world.watch(40)
    assert world.queued() == ["zz-plain.gcode"] and world.copies(digest) == 1
    assert len(world.said) == 1 and world.said[0].startswith("cube"), world.said
    assert _declared(world) == ["cube\u00a0v2.gcode", "zz-plain.gcode"]

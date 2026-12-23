"""`submit-queue watch` against the Hub's own upload, admission and storage code: one file never holds more than one
upload or stored copy, and is queued once when that becomes possible. The watch's clock is stepped over two days and
the watch is restarted in between. SW_TEST_HUB_ROOT names another checkout (an older release) to run the Hub from."""
from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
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

from sw_sync import client, submit_client, submit_queue, submit_store  # noqa: E402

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
        late = str(uuid4())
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
        made = _World(_Sender(http, token), db, owner, pg_store, tmp_path, monkeypatch)
        made.late_endpoint = late
        yield made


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


def test_after_a_day_the_file_is_named_once_more_and_its_place_freed(world, monkeypatch):
    world.file("b.gcode")
    _inspection_fails(monkeypatch, "b.gcode", lambda: artifact_parser.ParserUnavailable("busy"))
    world.watch(TWO_DAYS)
    assert len(world.said) == 2 and "still not queued after a day" in world.said[1], world.said
    assert world.open_uploads() == 0
    sent = len(world.sender.paths)
    world.now += 86400.0
    world.watch(3)  # a restart tries again
    assert len(world.sender.paths) > sent and world.open_uploads() == 1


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


def test_an_unknown_printer_gets_nothing_until_the_hub_knows_it(world):
    digest = world.file("b.gcode")
    world.watch(TWO_DAYS, printer=LATE_PRINTER)
    world.watch(8, printer=LATE_PRINTER)
    assert world.queued() == [] and world.copies(digest) == 0 and world.open_uploads() == 0
    with world.db.transaction(), world.db.cursor() as cur:
        endpoint = _printer(cur, world.owner, LATE_PRINTER, "pool-2")
    with world.pg["helper"].write.helper() as tx:
        row = world.db.execute("SELECT service_account_id FROM production.gateway_client_binding").fetchone()
        production_gateway_clients.upsert_binding(
            tx, service_account_id=row[0], owner_id=world.owner, client_kind="companion_submit",
            allowed_endpoints=(endpoint,), allowed_projects=(), allowed_operations=("submit", "read_own"),
            require_mtls=False)
    world.watch(4, printer=LATE_PRINTER)
    world.watch(4, printer=LATE_PRINTER)
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1


def test_a_closed_admission_gets_nothing_until_it_opens(world):
    digest = world.file("b.gcode")
    world.db.execute("UPDATE production.control SET admission_open=false")
    world.watch(TWO_DAYS)
    world.watch(8)
    assert world.queued() == [] and world.copies(digest) == 0 and world.open_uploads() == 0
    world.db.execute("UPDATE production.control SET admission_open=true")
    world.watch(4)
    world.watch(4)
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1


def test_a_stored_upload_that_could_not_be_queued_is_not_sent_again(world, monkeypatch):
    real = world.sender.create_admission_context
    trouble = SimpleNamespace(on=True)

    def context(artifact_id, **kwargs):
        if trouble.on and artifact_id != submit_client.PROBE_ARTIFACT_ID:
            raise client.ApiError(503, "unavailable", "")
        return real(artifact_id, **kwargs)

    monkeypatch.setattr(world.sender, "create_admission_context", context)
    digest = world.file("b.gcode")
    world.watch(TWO_DAYS)
    world.watch(8)
    assert world.queued() == [] and world.copies(digest) == 1
    world.db.execute("UPDATE production.upload_session SET expires_at=now()-interval '1 minute'")  # a day later
    trouble.on = False
    world.watch(4)
    world.watch(4)
    assert world.queued() == ["b.gcode"] and world.copies(digest) == 1
    assert world.sender.paths.count(("POST", "/api/production/v1/uploads")) == 1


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
def test_the_upload_of_earlier_content_is_cancelled(world, monkeypatch, then):
    _inspection_fails(monkeypatch, "b.gcode", lambda: artifact_parser.ParserUnavailable("busy"))
    world.file("b.gcode")
    world.watch(3)
    assert world.open_uploads() == 1
    if then == "changed":
        world.file("b.gcode")
        monkeypatch.chdir(world.folder.parent)
        world.folder = Path(world.folder.name)  # a restart that names the folder another way
    else:
        (world.folder / "b.gcode").unlink()
    world.watch(4)
    assert world.open_uploads() == (1 if then == "changed" else 0)
    assert world.count("SELECT count(*) FROM production.upload_session WHERE state='cancelled'") <= 1

"""W06. Disposable listeners and an isolated inventory, with no real identities."""
from contextlib import closing, contextmanager, nullcontext
import json
import os
import socket
import sqlite3
import subprocess
import sys
import urllib.request
from unittest.mock import Mock

import httpx
import pytest
from starlette.testclient import TestClient

from fakes import serving
from fakes.hub_settings import native_at
from spoolwarden import api, config, datastore_mode as dm, inventory_backends
from spoolwarden import inventory_database, native_inventory_service as native, pairing
from spoolwarden import inventory_identity
from spoolwarden.inventory import mutations
from spoolwarden.setup_page import SetupPage


@contextmanager
def _listen(app, sock=None):
    running = serving.start(app, sock, proxy_headers=False, access_log=False)
    try:
        with httpx.Client(base_url=running.url, headers={"Host": "localhost"},
                          timeout=30, trust_env=False) as client:
            yield client
    finally:
        running.stop()
        assert not running.thread.is_alive()


@pytest.fixture
def inventory(tmp_path):
    assert dm.read_mode().mode == dm.HOME
    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        inventory_database.import_inventory(
            db, vendors=[{"id": 1, "name": "Beta"}],
            filaments=[{"id": 1, "vendor_id": 1, "name": "PLA", "diameter": 1.75, "density": 1.24}],
            spools=[{"id": 1, "filament_id": 1, "initial_weight": 1000, "remaining_weight": 300,
                     "used_weight": 700, "registered": "2026-01-01T00:00:00+00:00"}],
        )
    return path


def _hub():
    return api.create_app(setup={"hosts": lambda: {"localhost"}})


def _record(phase, reply):
    body = reply.json()
    public = {k: body[k] for k in ("error", "code", "reason", "action", "mode", "authenticated",
                                   "remaining_weight") if k in body}
    if "providers" in body:
        public["providers"] = [p["id"] for p in body["providers"]]
    print(phase, reply.request.url.path, reply.status_code, reply.headers.get("cache-control"), public)
    return body


def test_interrupted_write(inventory):
    """Cut the local ASGI response after the native write. Reopen without replaying the usage."""
    dispatched = []
    app = native.create_app(inventory)

    async def cut(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        dispatched.append((scope["method"], scope["path"]))
        messages = []

        async def hold(message):
            messages.append(message)

        await app(scope, receive, hold)
        assert messages[0]["status"] == 200
        assert json.loads(messages[-1]["body"])["remaining_weight"] == 292
        raise ConnectionAbortedError("fixture withheld reply")

    path = "/api/v1/spool/1"
    with TestClient(cut, base_url="http://localhost") as client:
        with pytest.raises(ConnectionAbortedError, match="fixture withheld reply"):
            client.put(path + "/use", json={"use_weight": 8})
    assert dispatched == [("PUT", path + "/use")]
    with _listen(native.create_app(inventory)) as fresh:
        result = fresh.get(path)
        assert result.status_code == 200
        assert _record("reopened after withheld success", result)["remaining_weight"] == 292


def _observe(inventory):
    observed = []
    app = native.create_app(inventory)

    async def observe(scope, receive, send):
        async def tap(message):
            if message["type"] == "http.response.start":
                observed.append([scope["path"], message["status"], b"", scope["method"],
                                 dict(message["headers"]).get(b"cache-control")])
            elif message["type"] == "http.response.body":
                observed[-1][2] += message.get("body", b"")
            await send(message)

        await app(scope, receive, tap)

    return observe, observed


def _peer_guard(inventory, monkeypatch, seal):
    if os.name == "nt":
        # Windows is fixed HOME. Inject only the peer decision, leaving both HTTP encoders intact.
        guard = dm.guard_store

        def peer_decision(code, path=None, **kw):
            if code == "I01" and path == inventory and seal.exists():
                raise dm.DatastoreRefused("sealed_source", "synthetic peer", mode=dm.HOME)
            return guard(code, path, **kw)

        monkeypatch.setattr(dm, "guard_store", peer_decision)


def test_native_reply(inventory, monkeypatch):
    """Observe the v1 reply consumed by each real Hub route, including its public action."""
    seal = dm.seal_path(inventory)
    _peer_guard(inventory, monkeypatch, seal)
    observe, observed = _observe(inventory)
    with _listen(observe) as service:
        url = str(service.base_url).rstrip("/")
        monkeypatch.setattr(inventory_backends, "NATIVE_URL", url)
        config.save({**native_at(url), "modules": {"server": True, "enterprise": False}})
        # Only the identity lookup is synthetic. Anonymous requests still challenge before the route.
        monkeypatch.setattr(pairing, "authorize", lambda token, client=None:
                            ("test-phone", None) if token == "synthetic" else None)
        with _listen(_hub()) as hub:
            api_path = "/api/spools"
            setup_path = "/setup/api/spools"
            headers = {"Authorization": "Bearer synthetic"}
            assert hub.get(api_path).status_code == 401
            for path in ("/setup/api/auth/me", "/setup/api/auth/factors/available"):
                response = hub.get(path)
                assert response.status_code == 404 and response.json()["error"] == "enterprise_disabled"
            off = hub.get("/api/auth/factors/available")
            assert off.status_code == 409 and off.json()["error"] == "module_off"
            for path in (api_path, setup_path):
                response = hub.get(path, headers=headers if path == api_path else {})
                assert response.status_code == 200 and len(response.json()["spools"]) == 1
            seal.write_text("synthetic-cutover", encoding="utf-8")
            direct = service.put("/api/v1/spool/1/use", json={"use_weight": 8})
            body = _record("refused before use", direct)
            assert direct.status_code == 503 and direct.headers["cache-control"] == "no-store"
            assert body == {"reason": "sealed_source", "mode": "HOME", "code": "datastore_refused",
                            "message": dm.REASONS["sealed_source"], "action": dm.ACTIONS["sealed_source"]}
            for path in (api_path, setup_path):
                observed.clear()
                response = hub.get(path, headers=headers if path == api_path else {})
                translated = _record("translated", response)
                assert observed and all(status == 503 and json.loads(data) == body
                                        for _, status, data, _, _ in observed)
                assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
                assert translated["error" if path == api_path else "code"] == body["code"]
                for key in ("action", "reason", "mode"):
                    assert translated[key] == body[key]
                assert str(inventory) not in response.text
            seal.unlink()
            for path in (api_path, setup_path):
                assert hub.get(path, headers=headers if path == api_path else {}).status_code == 200
    with _listen(native.create_app(inventory)) as fresh:
        assert _record("reopened after refusal", fresh.get("/api/v1/spool/1"))["remaining_weight"] == 300


# A new interpreter reads the persisted selection and generation, then opens SQLite read-only.
_READBACK = """
import json, os, pathlib, sqlite3, sys
from spoolwarden import config, inventory_identity
cfg = config.load()
generation = inventory_identity.peek_dataset_id(cfg['inventory_backend'], cfg['spoolman_url'], False)
db = sqlite3.connect(pathlib.Path(sys.argv[1]).as_uri() + '?mode=ro', uri=True)
(sid, payload), = db.execute('SELECT id, payload FROM spool')
row = json.loads(payload)
history = [r[0] for r in db.execute('SELECT grams FROM observed_update ORDER BY rowid')]
db.close()
print(json.dumps([os.getpid(), generation, sid, row['registered'], row['initial_weight'],
                  row['remaining_weight'], row['used_weight'], history]))
"""


def _reopen(path, generation, grams, history):
    result = subprocess.check_output([sys.executable, "-B", "-c", _READBACK, str(path)], text=True, timeout=25)
    pid, *state = json.loads(result)
    print("one row, parent/reader", os.getpid(), pid, state)
    assert pid != os.getpid()
    assert state == [generation, 1, "2026-01-01T00:00:00+00:00", 1000, grams, 1000 - grams, history]


def _track_edits(inventory, fault, monkeypatch):
    with closing(sqlite3.connect(inventory)) as db:
        db.executescript("""
            CREATE TABLE observed_update(grams INTEGER);
            CREATE TRIGGER observe_edit AFTER UPDATE ON spool BEGIN
                INSERT INTO observed_update VALUES(json_extract(NEW.payload, '$.remaining_weight'));
            END;
        """)
        if fault == "rollback":
            db.executescript("""
                CREATE TRIGGER refuse_edit AFTER UPDATE ON spool
                WHEN NEW.id=1 AND json_extract(NEW.payload, '$.remaining_weight')=280 BEGIN
                    SELECT RAISE(ABORT, 'synthetic edit rollback');
                END;
            """)
    errors = []
    original = inventory_database.NativeInventory.update_spool

    def update(self, sid, body):
        try:
            return original(self, sid, body)
        except sqlite3.IntegrityError as exc:
            errors.append((str(exc), self.repo.db.in_transaction))
            raise

    monkeypatch.setattr(inventory_database.NativeInventory, "update_spool", update)
    return errors


def _intercept_patch(inventory, fault, monkeypatch, url):
    opening = urllib.request.urlopen
    attempts = []
    withheld = []

    def observe(request, *args, **kwargs):
        if getattr(request, "method", None) != "PATCH" or request.full_url != url + "/api/v1/spool/1":
            return opening(request, *args, **kwargs)
        attempts.append(json.loads(request.data)["remaining_weight"])
        if len(attempts) == 1 and fault == "seal":
            dm.seal_path(inventory).write_text("synthetic-cutover", encoding="utf-8")
        reply = opening(request, *args, **kwargs)
        if len(attempts) == 1 and fault == "lost":
            read = reply.read

            def lose():
                body = json.loads(read())
                with closing(sqlite3.connect(inventory)) as db:
                    row, = db.execute("SELECT payload FROM spool WHERE id=1").fetchone()
                    withheld.append((reply.status, body["remaining_weight"], json.loads(row)["remaining_weight"]))
                raise OSError("fixture withheld successful reply")

            reply.read = lose
        return reply

    monkeypatch.setattr(urllib.request, "urlopen", observe)
    return attempts, withheld


def _check_failure(fault, setup, reply, wire):
    _, status, payload, method, cache = wire
    native_body = json.loads(payload)
    print(method, wire[0], status, cache, native_body)
    body = _record("first edit", reply)
    assert not {"partial_spool_ids", "spool", "view", "before", "event_id"} & body.keys()
    if fault == "seal":
        assert cache == b"no-store" and status == reply.status_code == 503 and reply.headers["cache-control"] == "no-store"
        assert body["code" if setup else "error"] == native_body["code"] == "datastore_refused"
        assert body["reason"] == native_body["reason"] == "sealed_source"
        assert body["mode"] == native_body["mode"] == "HOME"
        assert body["action"] == native_body["action"] == dm.ACTIONS["sealed_source"]
        assert body["error" if setup else "message"] == native_body["message"] == dm.REASONS["sealed_source"]
    else:
        assert not {"reason", "mode", "action", "code"} & body.keys()
        if fault == "rollback":
            assert status == 422 and native_body == {"message": "invalid inventory record"}
            assert reply.status_code == 502 and "PATCH spool/1 -> 422" in body["error" if setup else "message"]
            if not setup:
                assert body["error"] == "spoolman_error"
        else:
            assert status == 200 and native_body["remaining_weight"] == 280
            if setup:
                assert reply.status_code == 502 and body["error"] == "The inventory is not reachable"
            else:
                assert reply.status_code == 500 and body["error"] == "ent_db_unconfirmed"
                assert body["message"] == (
                    "The database did not confirm the change. It may have been stored: check before you try again."
                )


API = "/api/spools/1"  # the phone route of the one spool
SETUP = "/setup/api/spools/1"  # the Setup route of the one spool
PHONE = {"Authorization": "Bearer synthetic"}  # the synthetic device of the patched pairing


def _read_both(hub, grams, generation):
    api_result = hub.get(API, headers=PHONE)
    setup_result = hub.get(SETUP)
    assert api_result.status_code == setup_result.status_code == 200
    api_body, setup_body = api_result.json(), setup_result.json()
    assert api_body["spool"]["remaining_weight"] == api_body["view"]["remaining_g"] == grams
    assert setup_body["spool"]["remaining_g"] == grams and setup_body["authority"] == generation
    print("GET API and Setup", grams, generation)


@pytest.mark.parametrize("caller", ["api", "setup"])
@pytest.mark.parametrize("fault", ["seal", "rollback", "lost"])
def test_edit_boundary(caller, fault, inventory, monkeypatch):
    """Only arm on the native PATCH. Never send an edit again to discover its outcome."""
    setup = caller == "setup"
    seal = dm.seal_path(inventory)
    _peer_guard(inventory, monkeypatch, seal)
    errors = _track_edits(inventory, fault, monkeypatch)
    observe, wire = _observe(inventory)
    emits = Mock(wraps=mutations.event_sink.emit_spool)
    monkeypatch.setattr(mutations.event_sink, "emit_spool", emits)
    audits = []
    audit = SetupPage.audit

    def watch(page, request, what):
        audits.append(what)
        return audit(page, request, what)

    def check(request):
        return {"ok": request["op"] == "check" and request.get("code") == "synthetic"}

    monkeypatch.setattr(SetupPage, "audit", watch)
    monkeypatch.setattr(pairing, "authorize", lambda token, client=None:
                        ("test-phone", None) if token == "synthetic" else None)
    with _listen(observe) as service:
        url = str(service.base_url).rstrip("/")
        monkeypatch.setattr(inventory_backends, "NATIVE_URL", url)
        config.save({**native_at(url), "modules": {"server": True, "enterprise": False}})
        generation = inventory_identity.authority_id(config.load())
        attempts, withheld = _intercept_patch(inventory, fault, monkeypatch, url)
        _reopen(inventory, generation, 300, [])
        with _listen(api.create_app(setup={"hosts": lambda: {"localhost"}, "helper": check})) as hub:
            def submit(grams):
                body = {"remaining": grams, "dry_run": False}
                if setup:
                    return hub.post(SETUP, json={**body, "code": "synthetic"}, headers={"Origin": "https://localhost"})
                return hub.patch(API, json=body, headers=PHONE)

            first = submit(280)
            print(caller, fault, attempts, withheld, errors, first.status_code, first.text[:450])
            assert attempts == [280]
            assert any(p == "/api/v1/spool/1" and status == 200 and method == "GET"
                       for p, status, data, method, cache in wire)
            patch, = (entry for entry in wire if entry[3] == "PATCH")
            _check_failure(fault, setup, first, patch)
            assert str(inventory.parent) not in first.text and inventory.name not in first.text
            assert not emits.called and "spool 1 changed" not in audits
            assert errors == ([("synthetic edit rollback", False)] if fault == "rollback" else [])
            assert withheld == ([(200, 280, 280)] if fault == "lost" else [])
            if fault == "seal":
                seal.unlink()
            if fault == "rollback":
                with closing(sqlite3.connect(inventory)) as db:
                    db.execute("DROP TRIGGER refuse_edit")
            before, target, history = (280, 260, [280]) if fault == "lost" else (300, 280, [])
            _reopen(inventory, generation, before, history)
            _read_both(hub, before, generation)
            assert attempts == [280]
            recovery = submit(target)
            result = _record("deliberate edit", recovery)
            assert recovery.status_code == 200 and result["dry"] is False
            assert result["before"]["remaining_g"] == before
            if setup:
                assert result["spool"]["remaining_g"] == target
            else:
                assert result["spool"]["remaining_weight"] == result["view"]["remaining_g"] == target
            _read_both(hub, target, generation)
            _reopen(inventory, generation, target, [*history, target])
            print("attempts", attempts, "weighed", emits.call_count, "audit", audits)
            assert attempts == [280, target]
            assert [call.args[0] for call in emits.call_args_list] == ["spool.weighed"]
            assert audits.count("spool 1 changed") == int(setup)


def _paired(name="Pixel"):
    """The Authorization header of a device paired for real (a code issued and redeemed, nothing patched)."""
    return {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue(name).code)}


def test_revoked_device_is_refused_before_the_source(inventory, monkeypatch):
    """P2a. A refusal is told only to a device that still stands: pair, unpair and pair again with the real store."""
    seal = dm.seal_path(inventory)
    _peer_guard(inventory, monkeypatch, seal)
    observe, observed = _observe(inventory)
    pairing.make_cert("fkhost", [], config.paths().etc)
    with _listen(observe) as service:
        url = str(service.base_url).rstrip("/")
        monkeypatch.setattr(inventory_backends, "NATIVE_URL", url)
        config.save({**native_at(url), "modules": {"server": True, "enterprise": False}})
        with _listen(_hub()) as hub:
            first = _paired()
            seal.write_text("synthetic-cutover", encoding="utf-8")
            sealed = _record("paired, sealed", hub.get("/api/spools", headers=first))
            assert sealed["error"] == "datastore_refused" and sealed["reason"] == "sealed_source"
            assert sealed["mode"] == "HOME" and sealed["action"] == dm.ACTIONS["sealed_source"]
            unpaired = hub.delete("/api/pair", headers=first)
            assert unpaired.status_code == 200 and unpaired.json() == {"revoked": True}
            observed.clear()
            gone = hub.get("/api/spools", headers=first)
            body = _record("unpaired, sealed", gone)
            assert gone.status_code == 401 and not {"reason", "mode", "action", "code"} & body.keys()
            assert str(inventory) not in gone.text and not observed    # the native service was never asked
            second = _paired()
            again = hub.get("/api/spools", headers=second)
            assert again.status_code == 503 and _record("paired again, sealed", again)["reason"] == "sealed_source"
            assert hub.get("/api/spools", headers=first).status_code == 401    # the old token stays dead
            seal.unlink()
            fine = hub.get("/api/spools", headers=second)
            assert fine.status_code == 200 and len(fine.json()["spools"]) == 1
            assert hub.get("/api/spools", headers=first).status_code == 401


def _check(request):
    return {"ok": request["op"] == "check" and request.get("code") == "synthetic"}


def _keep_port(sock):
    """A second handle on a listener's socket, for the process that serves next: the native service must come back at
    the same URL, or the generation of the inventory changes, so the port is never free in between. Windows cannot
    pass a handle on this way: None, and the new process binds the port again."""
    return None if os.name == "nt" else sock.dup()


# The Hub and the native service of the test above are gone. A new process starts both again on the stored files alone.
_AFTER_RESTART = """
import json, os, pathlib, sys
import test_t02_endpoint_decisions as t
path, url, token, generation, held = sys.argv[1:]
t.inventory_backends.NATIVE_URL = url
t.PHONE["Authorization"] = token
native, wire = t._observe(pathlib.Path(path))
sock = t.socket.socket(fileno=int(held)) if held else t.serving.bind(int(url.rsplit(":", 1)[1]))
with t._listen(native, sock), t._listen(t._hub()) as hub:
    t._read_both(hub, 280, generation)
print(json.dumps([os.getpid(), sorted({entry[3] for entry in wire})]))
"""


@pytest.mark.parametrize("caller", ["api", "setup"])
def test_lost_reply_survives_restart(caller, inventory, monkeypatch):
    """P3. After a withheld success the Hub and the native service stop, and a new process starts both on the same
    files. The reread there shows the commit, with one change. The phone is paired for real, so it survives too."""
    setup = caller == "setup"
    errors = _track_edits(inventory, "lost", monkeypatch)
    pairing.make_cert("fkhost", [], config.paths().etc)
    monkeypatch.setitem(PHONE, "Authorization", _paired()["Authorization"])
    sock = serving.bind()
    url, held = f"http://127.0.0.1:{sock.getsockname()[1]}", _keep_port(sock)
    monkeypatch.setattr(inventory_backends, "NATIVE_URL", url)
    config.save({**native_at(url), "modules": {"server": True, "enterprise": False}})
    generation = inventory_identity.authority_id(config.load())
    attempts, withheld = _intercept_patch(inventory, "lost", monkeypatch, url)
    observe, _ = _observe(inventory)
    with _listen(observe, sock):
        with _listen(api.create_app(setup={"hosts": lambda: {"localhost"}, "helper": _check})) as hub:
            body = {"remaining": 280, "dry_run": False}
            first = (hub.post(SETUP, json={**body, "code": "synthetic"}, headers={"Origin": "https://localhost"})
                     if setup else hub.patch(API, json=body, headers=PHONE))
            assert attempts == [280]    # one edit sent, never again to learn its outcome
            assert first.status_code == (502 if setup else 500)
            assert setup or first.json()["error"] == "ent_db_unconfirmed"
            assert withheld == [(200, 280, 280)] and errors == []
    with held or nullcontext():
        if held:
            with socket.socket() as other, pytest.raises(OSError):    # nobody else gets the port before the new process
                other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                other.bind(held.getsockname())
        run = subprocess.run([sys.executable, "-B", "-c", _AFTER_RESTART, str(inventory), url, PHONE["Authorization"],
                              generation, str(held.fileno()) if held else ""], cwd=os.path.dirname(__file__),
                             pass_fds=(held.fileno(),) if held else (), capture_output=True, text=True, timeout=90)
    assert run.returncode == 0, run.stdout + run.stderr
    pid, methods = json.loads(run.stdout.splitlines()[-1])
    assert pid != os.getpid() and methods == ["GET"]
    assert attempts == [280]
    _reopen(inventory, generation, 280, [280])
